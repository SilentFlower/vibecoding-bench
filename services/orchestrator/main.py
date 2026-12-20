"""
vibecoding bench · Orchestrator

职责：
  1. 账号 / 题库 / 任务 / 运行 的 CRUD（SQLite 持久化）
  2. 调度：每账号信号量 = 2，超出排队；任务指定账号派发
  3. 起 sidecar（透明代理 + MITM）→ 起 worker（claude code）→ 等结果 → 清理
  4. 静态托管 WebUI / SSE 推送状态
"""
from __future__ import annotations

from database_migrations import apply_migrations
from database_schema import initialize_session_schema

from database_schema import _SCHEMA, _ensure_column

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import random
import re
import secrets
import shutil
import shlex
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from contextlib import ExitStack, asynccontextmanager, contextmanager, nullcontext
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from stat import S_ISREG
from typing import Annotated, Literal, Optional, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import docker
from docker.errors import DockerException, NotFound
from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from native_capture import CaptureExpired, read_capture
from agy_runtime.capture import read_snapshot as read_agy_snapshot, save_ingress as save_agy_ingress
from native_capture_policy import capture_enabled as native_capture_enabled
from agy_auth import ALLOWED_ACTIONS as AGY_AUTH_ACTIONS, safe_error_summary as safe_agy_auth_error_summary
from agy_environment import lookup as lookup_agy_environment
from agy_migration import AgyMigrationCoordinator
from agy_placement import AgyPlacement
from native_kernel_upgrade import status as native_kernel_status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import request_validation_exception_handler
from pydantic import BaseModel, ConfigDict, StrictBool, StrictFloat, StrictInt, StrictStr, ValidationError
from cpu_resources import read_resources as read_cpu_resources, set_resources as set_cpu_resources
from content_capture_settings import read_settings as read_content_capture, set_settings as set_content_capture
from native_criu_settings import read_settings as read_criu, set_settings as set_criu
from native_sender import NativePreparationBlocked
from requests.exceptions import RequestException
from sse_starlette.sse import EventSourceResponse
from starlette.websockets import WebSocketState

from quota_protocol import merge_quota_observation, passive_recovery_decision, quota_decision, quota_observation, quota_timestamp, warmup_quota_decision, warmup_sample_used
from account_environment_deletion import archive_environment, remember_deletion
from account_runtime import AccountRuntime, RuntimeBusy, RuntimeCapacityUnavailable, V3_DEFAULT_TIMEZONE, atomic_json, derive_v3_fingerprint
from agy_kernel_release import KernelPreset
from account_work_control import AccountWorkCoordinator
from oauth_refresh_probe import OAUTH_REFRESH_SCRIPT, execute_oauth_refresh_probe
from account_update_identity import role_release
from cluster_stopped_api import stopped_node_router
from cluster_api import cluster_router
from cluster_service import ClusterService
from cluster_environment_control import RemoteEnvironmentControl
from cluster_execution_store import NodeExecutions
from cluster_projects_terminal import ClusterProjectsTerminal
from cluster_quota import RemoteApiQuota, RemoteTerminalQuota, register_api_quota_cursor
from cluster_runner import ClusterRunner
from cluster_credential_refresh import RemoteCredentialRefresh
from cluster_login_runner import ClusterAccountLogins
from cluster_draft_login_runner import ClusterDraftLogins
from cluster_draft_login_contract import DraftLoginPreparation, DraftLoginSettings, DraftLoginWork, draft_preparation_sha256
from cluster_bound_login_runner import ClusterBoundAccountLogins
from cluster_quiesce import quiesce_remote
from cluster_owner_runner import RemoteOwnerTransitions
from oauth_status import read_oauth_status, oauth_expiry_status
from quota_probe import QUOTA_PROBE_SCRIPT
from cluster_legacy_project_io import ClusterLegacyProjectIO
from cluster_run_programs import RemoteRunPrograms
from cluster_continue_contract import ContinueTask, ContinueWork
from cluster_continue_runner import ClusterContinues
from continue_pty import open_continue_pty
from cluster_store import ClusterStore, NodeRemoved
from cluster_terminal_sessions import TerminalSessions
from cluster_execution_grants import ExecutionScope
from cluster_transport import node_transport_router
from tui_kernel_api import tui_kernel_router
from cluster_nodes import AccountNodeChange
from cluster_migration_api import MigrationOperations, migration_router
from cluster_migration_runner import MigrationCoordinator
from credential_ownership import CredentialOwnership
from cli_quota import statusline_quota_observation
from cli_telemetry_policy import cli_telemetry_environment, cli_telemetry_mode
from capture_artifacts import _capture_files, _read_capture_index, _redact_capture_headers, _redact_capture_record, _redact_capture_value, capture_context_json, capture_summary, capture_file_preview
from login_terminal import authorization_url
from login_drafts import LoginDraftStore
from proxy_references import collect_references
from task_proxy import TaskProxyActivity, ProxySelectionConflict, read_account as read_proxy_account, snapshot as task_proxy_snapshot, save_selection as save_task_proxy_selection
from proxy_sync import synchronize_proxy
from physical_features import physical_features_summary
from run_windows import normalize_run_window, run_window_snapshot
from project_library import ProjectLibrary, safe_relative
from project_library_preparation import load_prepared_library
from run_artifacts import list_workspace_files, read_workspace_file
from run_usage import native_session_usage, run_usage, usage_input_tokens
from project_requester_settings import ProjectRequesterSettings
from project_scenarios import initialize_scenario_schema
from project_iteration import PROJECT_RUN_KIND, PROJECT_RUN_KINDS, PROJECT_SCHEMA, ProjectIterationManager, initialize_plan_schema
from project_verifier import ProjectVerifier
from projects import PROJECTS_SCHEMA, ProjectsService
from projects_api import projects_router
from projects_catalog import ProjectsCatalog
from projects_pi import ProjectsPi
from projects_runtime import ProjectsTerminal
from projects_verification import ProjectsVerification
from pi_owners import AccountPiOwners
from warmup_pi_api import warmup_pi_router
from system_update_gate import UPDATE_GATE, background_activity, scheduled_activity, startup_database_verified, update_open
from system_update_rollout import tui_install_node, tui_install_record
from system_updates import SystemUpdateAdmissionMiddleware, system_updates_router, wait_for_gateway_start
from projects_warmup import migrate_warmup_configuration, warmup_migration_blocker
from topic_library import (decode_followup_timing, decode_followups, encode_followups, parse_topics,
    sample_followup_timing, sample_followups)


# ============== 配置 ==============
# 启动时拒绝非法部署值，避免错误配置到实际作业启动时才暴露。
cli_telemetry_mode()
# 容器内路径
BENCH_DATA = Path(os.environ.get("BENCH_DATA", "/data"))
DB_PATH = BENCH_DATA / "db.sqlite"
PROFILES_DIR = BENCH_DATA / "profiles"
FLOWS_DIR = BENCH_DATA / "flows"
WORKSPACES_DIR = BENCH_DATA / "workspaces"
CA_DIR = BENCH_DATA / "ca"
TOPICS_FILE = Path(os.environ.get("TOPICS_FILE", "/repo/topics.md"))
WEBUI_DIR = Path(os.environ.get("WEBUI_DIR", "/webui"))
PROJECT_LIBRARY_DIR = Path(os.environ.get("PROJECT_LIBRARY_DIR",
    str(Path(__file__).resolve().parent.parent.parent / "resources/project-library") if (Path(__file__).resolve().parent.parent.parent / "resources/project-library").is_dir() else "/repo/project_library"))

# 宿主机路径（用于让 docker daemon 给 sibling 容器挂载 volume；与容器内路径可能不同）
HOST_BENCH_DATA = Path(os.environ.get("HOST_BENCH_DATA", str(BENCH_DATA)))

WORKER_IMAGE = os.environ.get("WORKER_IMAGE", "vibebench-worker:latest")
SIDECAR_IMAGE = os.environ.get("SIDECAR_IMAGE", "vibebench-sidecar:latest")
V3_ENABLED = bool(os.environ.get("V3_DEPLOYMENT_ID"))
PROJECTS_AGENT_ENABLED = V3_ENABLED and os.environ.get('PROJECTS_AGENT_ENABLED', '1') != '0'
WARMUP_PI_ENABLED = V3_ENABLED and os.environ.get('WARMUP_PI_ENABLED', '1') != '0'
PER_ACCOUNT_CONCURRENCY = int(os.environ.get("PER_ACCOUNT_CONCURRENCY", "2"))
SIDECAR_READY_TIMEOUT = float(os.environ.get("SIDECAR_READY_TIMEOUT", "120"))
DNS_READY_HOST = os.environ.get("DNS_READY_HOST", "example.com")
_SIDECAR_DNS_READY_SH = (
    "grep -q '^nameserver 127[.]0[.]0[.]1' /etc/resolv.conf "
    "&& dig @127.0.0.1 \"$DNS_READY_HOST\" A +time=3 +tries=1 +short "
    "2>/dev/null | grep -q ."
)
_CLAUDE_MODEL_OVERRIDE_RE = re.compile(r"^[A-Za-z0-9._\-\[\]]+$")
_CLAUDE_CODE_VERSION_RE = re.compile(r"^[0-9]+[.][0-9]+[.][0-9]+(?:[-+][A-Za-z0-9._-]+)?$")
_RUNTIME_MODEL_SETTING_KEY = "claude_default_model"
_RUNTIME_EFFORT_SETTING_KEY = "claude_effort_level"
_RUNTIME_CLAUDE_CODE_VERSION_SETTING_KEY = "claude_code_version"
_CLAUDE_EFFORT_LEVELS = ("max", "xhigh", "high", "medium", "low")
_UPSTREAM_PROXY_SCHEMES = ("http", "socks5", "socks5h")
CC2API_BASE_URL = os.environ.get("CC2API_BASE_URL", "").strip().rstrip("/")
CC2API_ADMIN_PASSWORD = os.environ.get("CC2API_ADMIN_PASSWORD", "")
CC2API_REQUEST_TIMEOUT_SEC = float(os.environ.get("CC2API_REQUEST_TIMEOUT_SEC", "15"))
WARMUP_SCHEDULER_TICK_SEC = float(os.environ.get("WARMUP_SCHEDULER_TICK_SEC", "30"))
WARMUP_SYNC_RETRY_SEC = int(os.environ.get("WARMUP_SYNC_RETRY_SEC", "900"))
# 任务工程与新建 cc2api 账号共用已用额度默认值，避免两个入口漂移。
_DEFAULT_FIVE_HOUR_USAGE_LIMIT_PERCENT = 85
_DEFAULT_SEVEN_DAY_USAGE_LIMIT_PERCENT = 80
_CC2API_SECRET_RE = re.compile(r"(?:sk|ant)-[A-Za-z0-9_\-]{12,}")


def _normalize_claude_model_name(value: Optional[str], field_name: str) -> Optional[str]:
    """
    规范化 Claude Code 模型名，供环境配置和一次性 run 覆盖复用。

    :param value: 原始模型名
    :param field_name: 错误消息中展示的字段名
    :return: trim 后的模型名；空值返回 None
    """
    if value is None:
        return None
    model = value.strip()
    if not model:
        return None
    if len(model) > 128:
        raise ValueError(f"{field_name} 过长：最多 128 个字符")
    if not _CLAUDE_MODEL_OVERRIDE_RE.match(model):
        raise ValueError(
            f"{field_name} 包含非法字符：只允许字母、数字、点、下划线、短横线和 []"
        )
    return model


def _normalize_claude_effort_level(value: Optional[str], field_name: str) -> Optional[str]:
    """
    规范化 Claude Code 思考预算值。

    :param value: 原始思考预算值
    :param field_name: 错误消息中展示的字段名
    :return: 规范化后的枚举值；空值返回 None
    """
    if value is None:
        return None
    effort = value.strip().lower()
    if not effort:
        return None
    if effort not in _CLAUDE_EFFORT_LEVELS:
        allowed = ", ".join(_CLAUDE_EFFORT_LEVELS)
        raise ValueError(f"{field_name} 无效：只允许 {allowed}")
    return effort


def _normalize_claude_code_version(value: Optional[str], field_name: str) -> Optional[str]:
    """
    规范化 Claude Code CLI 版本号。

    :param value: 原始版本号
    :param field_name: 错误消息中展示的字段名
    :return: trim 后的版本号；空值返回 None
    """
    if value is None:
        return None
    version = value.strip()
    if not version:
        return None
    if len(version) > 64:
        raise ValueError(f"{field_name} 过长：最多 64 个字符")
    if not _CLAUDE_CODE_VERSION_RE.match(version):
        raise ValueError(
            f"{field_name} 无效：必须类似 2.1.195，只允许语义版本号和 -/+ 后缀"
        )
    return version


def _normalize_upstream_proxy_scheme(value: Optional[str]) -> str:
    """
    规范化账号上游代理协议。

    :param value: 原始代理协议
    :return: 规范化后的协议；空值返回兼容旧账号的 socks5
    """
    if value is None:
        return "socks5"
    scheme = value.strip().lower()
    if not scheme:
        return "socks5"
    if scheme not in _UPSTREAM_PROXY_SCHEMES:
        allowed = ", ".join(_UPSTREAM_PROXY_SCHEMES)
        raise ValueError(f"upstream_proxy_scheme 无效：只允许 {allowed}")
    return scheme


def _sidecar_proxy_env(proxy: dict) -> dict[str, str]:
    """
    生成 sidecar 上游代理环境变量，保留历史 SOCKS5 变量名以兼容脚本入口。

    :param proxy: accounts 表行或登录会话代理配置
    :return: sidecar 可直接使用的代理环境变量
    """
    scheme = _normalize_upstream_proxy_scheme(
        proxy.get("upstream_proxy_scheme") or proxy.get("scheme")
    )
    return {
        "UPSTREAM_PROXY_SCHEME": scheme,
        "UPSTREAM_SOCKS5_HOST": proxy.get("upstream_socks5_host") or proxy.get("host") or "",
        "UPSTREAM_SOCKS5_PORT": str(
            proxy.get("upstream_socks5_port") or proxy.get("port") or 1080
        ),
        "UPSTREAM_SOCKS5_USER": proxy.get("upstream_socks5_user") or proxy.get("user") or "",
        "UPSTREAM_SOCKS5_PASS": proxy.get("upstream_socks5_pass") or proxy.get("pass") or "",
    }


WORKER_USER = "node"
WORKER_HOME = "/home/node"
WORKER_UID = 1000
WORKER_GID = 1000
CLAUDE_CODE_VERSION = _normalize_claude_code_version(
    os.environ.get("CLAUDE_CODE_VERSION") or "2.1.293",
    "CLAUDE_CODE_VERSION",
) or "2.1.293"
CLAUDE_CODE_EFFORT_LEVEL = _normalize_claude_effort_level(
    os.environ.get("CLAUDE_CODE_EFFORT_LEVEL") or "max",
    "CLAUDE_CODE_EFFORT_LEVEL",
) or "max"
CLAUDE_DEFAULT_MODEL = _normalize_claude_model_name(
    os.environ.get("CLAUDE_DEFAULT_MODEL") or "opus[1m]",
    "CLAUDE_DEFAULT_MODEL",
) or "opus[1m]"
SAVE_FULL_FLOWS = os.environ.get("SAVE_FULL_FLOWS", "0")
CLEAN_WORKSPACE_DEPS = os.environ.get("CLEAN_WORKSPACE_DEPS", "1")
TIMEOUT_WRAPUP_SEC = int(os.environ.get("TIMEOUT_WRAPUP_SEC", "600"))
OAUTH_CREDENTIAL_SYNC_INTERVAL_SEC = int(os.environ.get("OAUTH_CREDENTIAL_SYNC_INTERVAL_SEC", "15"))
OAUTH_401_PROFILE_WAIT_SEC = int(os.environ.get("OAUTH_401_PROFILE_WAIT_SEC", "90"))
CLAUDE_API_STALL_WATCHDOG_SEC = int(os.environ.get("CLAUDE_API_STALL_WATCHDOG_SEC", "400"))
CLAUDE_API_STALL_MAX_RECOVERIES = int(os.environ.get("CLAUDE_API_STALL_MAX_RECOVERIES", "1"))
CLAUDE_BUSY_INTERRUPT_GRACE_SEC = int(os.environ.get("CLAUDE_BUSY_INTERRUPT_GRACE_SEC", "8"))
CLAUDE_API_STALL_RECOVERY_PROMPT = os.environ.get("CLAUDE_API_STALL_RECOVERY_PROMPT", "")

# Cookie-Session 鉴权(可选,替代 Basic Auth 给前端做风格统一的登录页):
# - WEBUI_USER + WEBUI_PASS 都填才启用,任一为空则旁路放行(本地开发)
# - WEBUI_SESSION_SECRET 用于 HMAC 签名 cookie;留空 = 进程启动随机生成
#   (单进程可用,但 orchestrator 重启会注销所有会话 → 生产建议显式设置)
# - WebSocket 路由由 sid(uuid4 12 hex ≈ 48 位熵)间接保护:sid 仅由已通过
#   鉴权的 POST /login/start 生成,直接访问 WS 拿不到合法 sid
WEBUI_USER = os.environ.get("WEBUI_USER", "")
WEBUI_PASS = os.environ.get("WEBUI_PASS", "")
_AUTH_ENABLED = bool(WEBUI_USER and WEBUI_PASS)
_SESSION_SECRET = os.environ.get("WEBUI_SESSION_SECRET") or secrets.token_hex(32)
_SESSION_TTL = 7 * 24 * 3600  # 7 天
_SESSION_COOKIE = "vb_v3_session" if V3_ENABLED else "vb_session"
_DEFAULT_CLAUDE_SETTINGS: dict[str, object] = {
    "env": {
        "CLAUDE_CODE_EFFORT_LEVEL": CLAUDE_CODE_EFFORT_LEVEL,
    },
    "permissions": {
        "defaultMode": "bypassPermissions",
        "allow": [
            "Bash",
            "BashOutput",
            "Edit",
            "Glob",
            "Grep",
            "KillShell",
            "NotebookEdit",
            "Read",
            "SlashCommand",
            "Task",
            "TodoWrite",
            "WebFetch",
            "WebSearch",
            "Write",
        ],
        "deny": [],
    },
    "skipDangerousModePermissionPrompt": True,
    "autoMemoryEnabled": False,
    "theme": "dark",
    "model": "opus[1m]",
}
_DEFAULT_CLAUDE_TOP_CONFIG: dict[str, object] = {
    "hasCompletedOnboarding": True,
    "bypassPermissionsModeAccepted": True,
    # 新版 Auto 推荐菜单会消费题目提交的回车，自动任务必须跳过该首次引导。
    "hasSeenAutoDefaultNudge": True,
    "projects": {
        "/workspace": {
            "hasTrustDialogAccepted": True,
        },
    },
}
_PROFILE_SYNC_FILES = (".credentials.json", "settings.json", ".claude.json")
_PROFILE_CONFIG_SYNC_FILES = ("settings.json", ".claude.json")
_TERMINAL_RUN_STATUSES = {"success", "failed", "timeout", "stopped", "auth_failed"}
OAUTH_REFRESH_INTERVAL_SEC = 60
OAUTH_REFRESH_BUFFER_SEC = 10 * 60
_profile_locks: dict[str, threading.Lock] = {}
_profile_locks_lock = threading.Lock()
_oauth_owner_locks: dict[str, threading.Lock] = {}
_oauth_owner_locks_lock = threading.Lock()
_cc2api_binding_lock = threading.Lock()
_run_stop_locks: dict[str, threading.RLock] = {}
_run_stop_locks_lock = threading.Lock()


def _profile_lock(account_name: str) -> threading.Lock:
    """
    获取账号 profile 的进程内互斥锁。

    :param account_name: accounts.name 字段
    :return: 该账号对应的 threading.Lock
    """
    with _profile_locks_lock:
        if account_name not in _profile_locks:
            _profile_locks[account_name] = threading.Lock()
        return _profile_locks[account_name]


def _oauth_owner_lock(account_name: str) -> threading.Lock:
    """
    获取账号 OAuth 所有权切换锁。

    :param account_name: accounts.name 字段
    :return: 串行化 worker 启动与 cc2api 绑定切换的账号级锁
    """
    with _oauth_owner_locks_lock:
        if account_name not in _oauth_owner_locks:
            _oauth_owner_locks[account_name] = threading.Lock()
        return _oauth_owner_locks[account_name]


def _usage_input_tokens(usage: dict) -> int:
    """
    计算一次 Claude usage 的输入 token 总量。

    :param usage: Claude usage 对象
    :return: 普通输入 + cache 写入 + cache 读取 token
    """
    return usage_input_tokens(usage)


def _merge_claude_settings(existing: object, defaults: dict[str, object]) -> dict[str, object]:
    """
    递归合并 Claude settings，保留未知字段并让项目默认值覆盖同名字段。

    :param existing: 现有 settings.json 解析结果；非对象时视为空配置
    :param defaults: 项目要求写入的默认 settings
    :return: 合并后的 settings 对象
    """
    merged = dict(existing) if isinstance(existing, dict) else {}
    # hooks/statusLine 必须只存在于单次 run 的 workspace local settings。
    # 早期 quota 探测把 statusLine 写进 profile 后，会污染后续 task 并制造错误完成信号。
    merged.pop("hooks", None)
    merged.pop("statusLine", None)
    for key, value in defaults.items():
        old_value = merged.get(key)
        if isinstance(old_value, dict) and isinstance(value, dict):
            merged[key] = _merge_claude_settings(old_value, value)
        else:
            merged[key] = value
    return merged


def _persist_default_claude_settings(profile_dir: Path) -> None:
    """
    把默认 settings.json 持久化进账号 profile 目录。

    :param profile_dir: `data/profiles/<account>` 对应目录
    :return: None
    """
    profile_dir.mkdir(parents=True, exist_ok=True)
    settings_path = profile_dir / "settings.json"
    existing: object = {}
    if settings_path.exists():
        try:
            existing = json.loads(settings_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            # 先备份坏文件再覆盖，避免 Claude 写半截时把现场直接抹掉。
            backup = profile_dir / f"settings.json.invalid.{int(time.time())}"
            try:
                shutil.copy2(settings_path, backup)
            except OSError:
                pass
    merged = _merge_claude_settings(existing, _DEFAULT_CLAUDE_SETTINGS)
    tmp_path = profile_dir / "settings.json.tmp"
    tmp_path.write_text(
        json.dumps(merged, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    tmp_path.replace(settings_path)
    _make_worker_owned(settings_path)


def _persist_default_claude_top_config(profile_dir: Path) -> None:
    """
    补齐顶层 `~/.claude.json` 里的本地启动 gate。

    :param profile_dir: `data/profiles/<account>` 对应目录
    :return: None
    """
    top_config_path = profile_dir / ".claude.json"
    if not top_config_path.exists():
        return
    try:
        existing = json.loads(top_config_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        # 顶层配置含 OAuth 身份信息；坏文件不应被默认值覆盖成空身份。
        backup = profile_dir / f".claude.json.invalid.{int(time.time())}"
        try:
            shutil.copy2(top_config_path, backup)
        except OSError:
            pass
        return
    if not isinstance(existing, dict):
        return
    merged = _merge_claude_top_config(existing, _DEFAULT_CLAUDE_TOP_CONFIG)
    tmp_path = profile_dir / ".claude.json.tmp"
    tmp_path.write_text(
        json.dumps(merged, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    tmp_path.replace(top_config_path)
    _make_worker_owned(top_config_path)


def _merge_claude_top_config(
    existing: object,
    defaults: dict[str, object],
) -> dict[str, object]:
    """
    递归补齐 Claude 顶层配置，并保留账号身份及已有项目状态。

    :param existing: 现有 `~/.claude.json` 解析结果
    :param defaults: 项目要求写入的顶层默认值
    :return: 合并后的顶层配置
    """
    merged = dict(existing) if isinstance(existing, dict) else {}
    for key, value in defaults.items():
        old_value = merged.get(key)
        if isinstance(old_value, dict) and isinstance(value, dict):
            merged[key] = _merge_claude_top_config(old_value, value)
        else:
            merged[key] = value
    return merged


def _make_worker_owned(path: Path) -> None:
    """
    让 worker 容器内的 node 用户可读写宿主挂载路径。

    docker bind mount 会保留宿主 uid/gid；orchestrator 以 root 创建的
    profile/workspace 如果不改属主，Claude 以非 root 跑时无法写配置或产物。
    """
    if not path.exists():
        return
    targets = [path]
    if path.is_dir():
        targets.extend(path.rglob("*"))
    for target in targets:
        try:
            os.chown(target, WORKER_UID, WORKER_GID)
        except OSError:
            # 某些宿主文件系统不支持 chown，保留 chmod 兜底。
            pass
        try:
            mode = target.stat().st_mode & 0o777
            if target.is_dir():
                os.chmod(target, mode | 0o700)
            else:
                os.chmod(target, mode | 0o600)
        except OSError:
            pass


def _copy_file_atomically(src: Path, dst: Path) -> None:
    """
    通过临时文件 + rename 原子替换目标文件。

    :param src: 源文件路径
    :param dst: 目标文件路径
    :return: None
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f"{dst.name}.tmp.{uuid.uuid4().hex}")
    shutil.copy2(src, tmp)
    tmp.replace(dst)
    _make_worker_owned(dst)


def _copy_profile_whitelist_to_claude_home(profile_dir: Path, claude_home_dir: Path) -> None:
    """
    把账号 profile 的认证白名单复制到某个 Claude home 目录。

    :param profile_dir: `data/profiles/<account>` 目录
    :param claude_home_dir: run/continue 容器挂载的 `.claude` 目录
    :return: None
    """
    claude_home_dir.mkdir(parents=True, exist_ok=True)
    for name in _PROFILE_SYNC_FILES:
        src = profile_dir / name
        if not src.exists() or not src.is_file():
            continue
        dst = claude_home_dir / name
        shutil.copy2(src, dst)
        _make_worker_owned(dst)


def _copy_claude_home_whitelist_to_profile(claude_home_dir: Path, profile_dir: Path) -> None:
    """
    兼容旧调用名：现在只回写运行时本地配置，不回写 OAuth 凭据。

    :param claude_home_dir: run workspace 下的 `.claude-home` 目录
    :param profile_dir: `data/profiles/<account>` 目录
    :return: None
    """
    _copy_claude_home_config_to_profile(claude_home_dir, profile_dir)


def _copy_claude_home_config_to_profile(claude_home_dir: Path, profile_dir: Path) -> None:
    """
    只把运行时本地配置回写到账号 profile，不回写 OAuth 凭据。

    :param claude_home_dir: run workspace 下的 `.claude-home` 目录
    :param profile_dir: `data/profiles/<account>` 目录
    :return: None
    """
    if not claude_home_dir.exists():
        return
    profile_dir.mkdir(parents=True, exist_ok=True)
    for name in _PROFILE_CONFIG_SYNC_FILES:
        src = claude_home_dir / name
        if not src.exists() or not src.is_file():
            continue
        dst = profile_dir / name
        try:
            _copy_file_atomically(src, dst)
        except OSError:
            pass
    _persist_default_claude_top_config(profile_dir)


def _read_account_oauth_status(account_name: str) -> dict[str, object]:
    """
    读取账号 profile 中的 OAuth access token 过期状态。

    :param account_name: accounts.name 字段
    :return: 仅包含过期时间和状态的安全对象，不返回 token 明文
    """
    return read_oauth_status(PROFILES_DIR / account_name / ".credentials.json")


def _remote_credential_owner(account: dict):
    """定位独立SSH账号的原当前所有者，明确本机返回None。"""
    if account_runtime and cluster_service and account.get('cc2api_account_id') is None:
        assignment=cluster_service.store.assignment(account['id'])
        if assignment['kind']=='ssh':
            if not cluster_runner or not cluster_runner.credentials:
                raise ValueError('所属节点的当前凭据所有者尚未准备')
            return cluster_runner.credentials
    return None


def _read_current_owner_material(account: dict) -> dict | None:
    """只供原受信所有权流程读取Node当前HOME材料。

    :param account: 已在owner锁内重读的账号。
    :return: 当前Node完整材料；明确本机返回None使用原读取器。
    """
    owner=_remote_credential_owner(account)
    return owner.read_material(account) if owner is not None else None


def _remote_account_logins(account: dict):
    """按当前人工归属选择已有账号的具体登录协调器。

    :param account: 当前已有账号。
    :return: SSH登录协调器；本机返回None。
    """
    if account_runtime and cluster_service and cluster_service.store.assignment(account['id'])['kind']=='ssh':
        coordinator=cluster_bound_logins if account.get('cc2api_account_id') is not None else cluster_logins
        if coordinator is None or not coordinator.routes(account):
            raise ValueError('所属节点的登录协调器尚未就绪')
        return coordinator
    return None


def _remote_draft_record(row: dict) -> Optional[dict]:
    """按中央持久记录识别节点草稿，服务或初始化缺口继续关闭本机回退。

    :param row: 原账号环境行。
    :return: 当前节点草稿记录；明确本机时为None。
    """
    if account_runtime is None:
        return None
    connection=get_db()
    try:
        table=connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='node_login_drafts'").fetchone()
        registered=(connection.execute('SELECT 1 FROM node_login_drafts WHERE environment_id=?',
            (row['environment_id'],)).fetchone() if table else None)
    finally:
        connection.close()
    if registered:
        if cluster_draft_logins is None:
            raise ValueError('原节点草稿登录服务尚未就绪')
        return cluster_draft_logins.ledger.find(row['environment_id'])
    marker_path=BENCH_DATA/'login-drafts'/(row['environment_id']+'.json')
    if not marker_path.exists() and not marker_path.is_symlink():
        return None
    marker=LoginDraftStore(account_runtime,get_db,_db_lock).record(row)
    if marker.get('node_id') is not None:
        raise ValueError('原节点草稿初始化尚需核对，请保留原资料')
    return None


def _remote_session_logins(session):
    """按会话冻结绑定定位原协调器，后续账号改绑仍保留历史结果。

    :param session: 已冻结的节点登录会话。
    :return: 原具体登录协调器。
    """
    coordinator=(cluster_draft_logins if session.draft_generation is not None else
        cluster_bound_logins if session.binding_id is not None else cluster_logins)
    if coordinator is None:
        raise ValueError('原节点登录协调器尚未就绪')
    return coordinator


def _read_remote_bound_identity(account: dict, configuration: dict) -> dict | None:
    """原Owner通过所属Node读取当前设备，明确本机沿用原来源。

    :param account: 原绑定账号。
    :param configuration: 原Gateway当前配置。
    :return: 无令牌设备身份；本机返回None。
    """
    coordinator=_remote_account_logins(account)
    return coordinator.identity_reader.read(account,configuration) if coordinator is not None else None


def _remote_reauth_idle(account: dict, record: dict) -> bool | None:
    """由原具体节点登录核验实际停止与租约释放。

    :param account: 原绑定账号。
    :param record: 原长期重授权记录。
    :return: 原Node核验结果；本机返回None。
    """
    coordinator=_remote_account_logins(account)
    return coordinator.owner_idle(account,record) if coordinator is not None else None


def _remote_reauth_publish(account: dict, snapshot: dict, record: dict, value: dict) -> bool | None:
    """原Owner收口时发布Gateway当前AT并核对原导入关联。

    :param account: 原绑定账号。
    :param snapshot: 原Gateway权威快照。
    :param record: 原长期重授权记录。
    :param value: 原所有权回执。
    :return: 原Node发布结果；本机返回None。
    """
    coordinator=_remote_account_logins(account)
    return coordinator.owner_publish(account,snapshot,record,value) if coordinator is not None else None


def _account_oauth_status(account: dict, *, observe: bool = False) -> dict:
    """按实际独立账号归属选择当前所有者状态。

    :param account: 当前账号行。
    :param observe: 后台或手动入口是否读取当前Node。
    :return: 无凭据状态；节点观察未知时保留unknown。
    """
    try:
        owner=_remote_credential_owner(account)
        if owner is not None:
            return owner.status(account,observe=observe)
    except Exception:
        return oauth_expiry_status(None,token_state='unknown')
    return _read_account_oauth_status(account['name'])


# ============== cc2api 集成 ==============
def _redact_cc2api_error(value: object) -> str:
    """
    生成可展示的 cc2api 错误摘要，同时移除可能混入的凭据。

    :param value: 下游错误字段或异常文本
    :return: 最长 300 字符的脱敏摘要
    """
    text = str(value or "cc2api 请求失败")
    text = _CC2API_SECRET_RE.sub("***", text)
    return text[:300]


def _mask_email(value: object) -> str:
    """
    对账号邮箱做最小展示脱敏。

    :param value: 原始邮箱
    :return: 脱敏邮箱；格式异常时返回空字符串
    """
    email = str(value or "").strip()
    if "@" not in email:
        return ""
    local, domain = email.split("@", 1)
    if not local or not domain:
        return ""
    visible = local[:2]
    return f"{visible}{'*' * max(3, len(local) - len(visible))}@{domain}"


def _normalize_identity_value(value: object) -> str:
    """
    规范化账号身份匹配字段。

    :param value: 邮箱或 UUID 原始值
    :return: trim 后的小写字符串
    """
    return str(value or "").strip().lower()


def _cc2api_error_detail_is_permanent(detail: str) -> bool:
    """
    从 cc2api 脱敏错误类别识别不应自动重试的凭据问题。

    :param detail: cc2api 返回的错误摘要
    :return: invalid_grant、账号状态或凭据结构错误返回 True
    """
    lowered = detail.lower()
    return any(
        marker in lowered
        for marker in (
            "invalid_grant",
            "account_on_hold",
            "not found",
            "不是 active",
            "not active",
            "不是 oauth",
            "not oauth",
            "refresh token is empty",
            "refresh token 为空",
            "credentials are incomplete",
            "credentials missing",
            "凭据不完整",
            "凭据缺少",
            "账号不存在",
            "账号已禁用",
            "账号不是 active",
            "账号不是 oauth",
        )
    )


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
        update_proof = UPDATE_GATE.proof() if os.environ.get('V3_UPDATE_GATE_DIR') else None
        request = urllib.request.Request(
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
                    or re.fullmatch(r"/admin/accounts/[0-9]+/(?:oauth-ownership|oauth-credentials/import(?:/[a-f0-9]{32})?|cli-process/import)", path) else {}),
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_sec if timeout is None else timeout) as response:
                raw = response.read(2 * 1024 * 1024)
        except urllib.error.HTTPError as exc:
            raw = exc.read(4096)
            detail = f"HTTP {exc.code}"
            try:
                data = json.loads(raw.decode("utf-8", errors="replace"))
                if isinstance(data, dict):
                    detail = _redact_cc2api_error(data.get("error") or data.get("detail") or detail)
            except json.JSONDecodeError:
                pass
            message = f"cc2api 请求失败：{detail}"
            if _cc2api_error_detail_is_permanent(detail):
                raise ValueError(message) from exc
            if exc.code in (401, 403, 408, 429) or exc.code >= 500:
                raise ConnectionError(message) from exc
            raise ValueError(message) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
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
            data = self._request("GET", "/admin/accounts?" + urllib.parse.urlencode(query))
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
    CC2API_BASE_URL,
    CC2API_ADMIN_PASSWORD,
    CC2API_REQUEST_TIMEOUT_SEC,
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
    profile_dir = profile_dir or PROFILES_DIR / account_name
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
    scheme = _normalize_upstream_proxy_scheme(account.get("upstream_proxy_scheme"))
    port = int(account.get("upstream_socks5_port") or 1080)
    user = urllib.parse.quote(str(account.get("upstream_socks5_user") or ""), safe="")
    password = urllib.parse.quote(str(account.get("upstream_socks5_pass") or ""), safe="")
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
    with _profile_lock(account_name):
        _sync_cc2api_credentials_to_profile_locked(account_name, snapshot)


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
    credentials_path = PROFILES_DIR / account_name / ".credentials.json"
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
    _make_worker_owned(credentials_path)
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
    with _profile_lock(account_name):
        snapshot = cc2api_client.resolve_credentials(
            int(cc2api_account_id),
            validity,
            force_refresh,
        )
        _sync_cc2api_credentials_to_profile_locked(account_name, snapshot)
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
    _make_worker_owned(path)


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
        "email_masked": _mask_email(account.get("email")),
        "status": str(account.get("status") or ""),
        "auth_type": str(account.get("auth_type") or ""),
        "account_uuid_present": bool(_normalize_identity_value(account.get("account_uuid"))),
    }


def _validate_cc2api_identity(profile: dict, cc2api_account: dict) -> None:
    """
    校验显式选择的 cc2api 账号与 bench profile 属于同一身份。

    :param profile: `_read_bench_profile_identity` 返回值
    :param cc2api_account: cc2api Account object
    :return: None
    """
    bench_uuid = _normalize_identity_value(profile.get("account_uuid"))
    cc_uuid = _normalize_identity_value(cc2api_account.get("account_uuid"))
    bench_email = _normalize_identity_value(profile.get("email"))
    cc_email = _normalize_identity_value(cc2api_account.get("email"))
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
    bench_uuid = _normalize_identity_value(profile.get("account_uuid"))
    bench_email = _normalize_identity_value(profile.get("email"))
    if bench_uuid:
        uuid_matches = [
            account
            for account in accounts
            if _normalize_identity_value(account.get("account_uuid")) == bench_uuid
        ]
        if len(uuid_matches) > 1:
            raise ValueError("多个 cc2api 账号使用了同一个 account UUID")
        email_conflicts = [
            account
            for account in accounts
            if _normalize_identity_value(account.get("email")) == bench_email
            and _normalize_identity_value(account.get("account_uuid"))
            and _normalize_identity_value(account.get("account_uuid")) != bench_uuid
        ]
        if email_conflicts:
            raise ValueError("cc2api 中存在相同邮箱但 account UUID 不同的账号")
        return uuid_matches[0] if uuid_matches else None

    email_matches = [
        account
        for account in accounts
        if _normalize_identity_value(account.get("email")) == bench_email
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
    if credential_ownership:
        credential_ownership.guard(account)
    cc2api_account_id = account.get("cc2api_account_id")
    if cc2api_account_id is None:
        raise ValueError("bench 账号尚未绑定 cc2api")
    try:
        snapshot = _resolve_and_sync_cc2api_credentials(
            str(account["name"]),
            int(cc2api_account_id),
            min_validity_seconds,
            force_refresh,
        )
    except (ValueError, ConnectionError):
        if credential_ownership:
            credential_ownership.observe_gateway_failure(account)
        raise
    if account_runtime and (not cluster_service or cluster_service.store.assignment(account['id'])['kind'] == 'local'):
        row = account_runtime._row(account["name"], account["id"])
        account_runtime.sync_credentials(row, account)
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

    with _oauth_owner_lock(account_name):
        conn = get_db()
        try:
            current_row = _get_available_account(conn, int(account_id))
            if not current_row:
                raise ValueError("bench 账号不存在或已停用")
            current = dict(current_row)
        finally:
            conn.close()
        current_binding = current.get("cc2api_account_id")
        if current_binding is None or int(current_binding) != int(expected_binding):
            raise ValueError("bench 账号的 cc2api 绑定已变化，请重试")
        return _sync_bound_account_credentials_locked(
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
    claude_code_version = _resolve_run_claude_code_version((extra or {}).get("CLAUDE_CODE_VERSION"))
    env = {
        "HOME": WORKER_HOME,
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
        relative_path = container_path.relative_to(BENCH_DATA)
    except ValueError:
        return container_path
    return HOST_BENCH_DATA / relative_path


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
        matches = [p.parent for p in FLOWS_DIR.rglob(f"{run_id}/stats.jsonl")] if run_id else []
        if not matches:
            raise ValueError(f"capture run {run_id or '(unknown)'} has no flows_dir")
        flows_dir = matches[0]

    # sibling sidecar 挂卷必须用宿主机路径；DB 里保存的是 orchestrator 容器内路径。
    if ensure_exists:
        flows_dir.mkdir(parents=True, exist_ok=True)
    return flows_dir, _host_bench_data_path(flows_dir)


# ============== DB ==============

_db_lock = threading.Lock()


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    """初始化版本化数据库并沿原规则填充空题库。@return None。"""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    verified = startup_database_verified(DB_PATH, 'bench')
    conn = get_db()
    try:
        apply_migrations(conn, verified_database=verified)
        with conn:
            _seed_topics_if_empty(conn)
    finally:
        conn.close()




# ============== Topics（SQLite 为主，topics.md 首次 seed）==============
def load_seed_topics() -> list[dict]:
    """通过共享解析器读取初始题面及独立补充，兼容无子行的历史材料。

    :return: 可直接用于首次 seed 的题目字段。
    """
    if not TOPICS_FILE.exists():
        return []
    result = []
    for topic in parse_topics(TOPICS_FILE):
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
    for topic in load_seed_topics():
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
    conn = get_db()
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
    return row if row and not _login_save_pending(conn, row["name"]) else None


def _login_save_pending(conn: sqlite3.Connection, name: str) -> bool:
    if not account_runtime:
        return False
    environment = conn.execute("SELECT * FROM account_environments WHERE name=?", (name,)).fetchone()
    if not environment:
        return False
    try:
        return LoginDraftStore(account_runtime, get_db, _db_lock).record(dict(environment))["phase"] == "submitting"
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
    if cluster_service:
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
    flows_prefix = str(FLOWS_DIR / account_name) + "/%"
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
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT value FROM app_settings WHERE key=?",
            (_RUNTIME_MODEL_SETTING_KEY,),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    try:
        return _normalize_claude_model_name(row["value"], "runtime_model")
    except ValueError:
        # SQLite 是运行态存储，遇到旧版本遗留坏值时不能静默传给 worker。
        raise ValueError("已保存的默认模型配置无效，请在 WebUI 运行页重置")


def effective_runtime_model() -> str:
    """
    返回普通 / 批量 run 当前生效的默认模型。

    :return: WebUI 覆盖值优先，否则返回 `.env` 的 CLAUDE_DEFAULT_MODEL
    """
    return get_runtime_model_setting() or CLAUDE_DEFAULT_MODEL


def save_runtime_model_setting(value: Optional[str]) -> Optional[str]:
    """
    保存或清除 WebUI 默认模型覆盖值。

    :param value: 用户提交的模型名；空值表示清除覆盖并回退到 `.env`
    :return: 保存后的模型名；清除覆盖时返回 None
    """
    try:
        model = _normalize_claude_model_name(value, "default_model")
    except ValueError as e:
        raise HTTPException(400, str(e))

    with _db_lock:
        conn = get_db()
        try:
            with conn:
                if model is None:
                    conn.execute(
                        "DELETE FROM app_settings WHERE key=?",
                        (_RUNTIME_MODEL_SETTING_KEY,),
                    )
                    return None
                conn.execute(
                    "INSERT INTO app_settings(key, value, updated_at) VALUES(?,?,julianday('now')) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=julianday('now')",
                    (_RUNTIME_MODEL_SETTING_KEY, model),
                )
                return model
        finally:
            conn.close()


def get_runtime_effort_setting() -> Optional[str]:
    """
    读取 WebUI 保存的普通 / 批量 run 思考预算覆盖值。

    :return: 思考预算覆盖值；未配置时返回 None
    """
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT value FROM app_settings WHERE key=?",
            (_RUNTIME_EFFORT_SETTING_KEY,),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    try:
        return _normalize_claude_effort_level(row["value"], "runtime_effort")
    except ValueError:
        # SQLite 是运行态存储，遇到旧版本遗留坏值时不能静默传给 worker。
        raise ValueError("已保存的思考预算配置无效，请在 WebUI 运行页重置")


def effective_runtime_effort() -> str:
    """
    返回普通 / 批量 run 当前生效的思考预算。

    :return: WebUI 覆盖值优先，否则返回 `.env` 的 CLAUDE_CODE_EFFORT_LEVEL
    """
    return get_runtime_effort_setting() or CLAUDE_CODE_EFFORT_LEVEL


def save_runtime_effort_setting(value: Optional[str]) -> Optional[str]:
    """
    保存或清除 WebUI 思考预算覆盖值。

    :param value: 用户提交的思考预算；空值表示清除覆盖并回退到 `.env`
    :return: 保存后的思考预算；清除覆盖时返回 None
    """
    try:
        effort = _normalize_claude_effort_level(value, "effort_level")
    except ValueError as e:
        raise HTTPException(400, str(e))

    with _db_lock:
        conn = get_db()
        try:
            with conn:
                if effort is None:
                    conn.execute(
                        "DELETE FROM app_settings WHERE key=?",
                        (_RUNTIME_EFFORT_SETTING_KEY,),
                    )
                    return None
                conn.execute(
                    "INSERT INTO app_settings(key, value, updated_at) VALUES(?,?,julianday('now')) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=julianday('now')",
                    (_RUNTIME_EFFORT_SETTING_KEY, effort),
                )
                return effort
        finally:
            conn.close()


def get_runtime_claude_code_version_setting() -> Optional[str]:
    """
    读取 WebUI 保存的 Claude Code 版本覆盖值。

    :return: Claude Code 版本覆盖值；未配置时返回 None
    """
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT value FROM app_settings WHERE key=?",
            (_RUNTIME_CLAUDE_CODE_VERSION_SETTING_KEY,),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    try:
        return _normalize_claude_code_version(row["value"], "runtime_claude_code_version")
    except ValueError:
        # SQLite 是运行态存储，遇到旧版本遗留坏值时不能静默传给 worker。
        raise ValueError("已保存的 Claude Code 版本配置无效，请在 WebUI 运行页重置")


def effective_claude_code_version() -> str:
    """
    返回当前新 worker 应使用的 Claude Code CLI 版本。

    :return: WebUI 覆盖值优先，否则返回 `.env` 的 CLAUDE_CODE_VERSION
    """
    return get_runtime_claude_code_version_setting() or CLAUDE_CODE_VERSION


def _resolve_account_cli_version(account: dict, value: Optional[str] = None) -> tuple[str, str]:
    """解析一次执行的精确版本及来源，不修改账号或全局设置。

    :param account: 已核对归属的账号；新账号草稿允许仅包含名称。
    :param value: 本次显式版本，空值表示继承账号配置。
    :return: 精确版本与 explicit/account/global 来源。
    """
    explicit = _normalize_claude_code_version(value, "claude_code_version")
    if explicit:
        return explicit, "explicit"
    configured = _normalize_claude_code_version(account.get("claude_code_version"), "account.claude_code_version")
    if configured:
        return configured, "account"
    return effective_claude_code_version(), "global"


def _account_cli_settings(account: dict) -> dict:
    """生成账号 CLI 配置的公开快照，不准备环境或启动执行。

    :param account: 当前账号行。
    :return: 权威配置、有效版本、来源及两个空间独立的抓包开关。
    """
    version, source = _resolve_account_cli_version(account)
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
        _normalize_claude_code_version(value, "run.claude_code_version")
        or effective_claude_code_version()
    )


def _ensure_run_claude_code_version(run: dict) -> str:
    """
    确保历史 run 在继续对话前拥有稳定的 Claude Code 版本快照。

    :param run: `runs` 表行字典
    :return: 已存在或刚补写的版本快照
    """
    version = _normalize_claude_code_version(
        run.get("claude_code_version"),
        "run.claude_code_version",
    )
    if version:
        return version

    recorded_version = None
    if account_runtime and run.get('environment_id') and run.get('execution_source'):
        connection = get_db()
        try:
            environment = connection.execute('SELECT * FROM account_environments WHERE environment_id=? AND account_id=?',
                (run['environment_id'], run['account_id'])).fetchone()
        finally:
            connection.close()
        if environment:
            root = account_runtime._root(dict(environment)) / 'runtime'
            source = run['execution_source']
            for path in (root / 'execution.json', root / 'executions' / (hashlib.sha256(source.encode()).hexdigest() + '.json')):
                if not path.is_file() or path.is_symlink():
                    continue
                proof = json.loads(path.read_text())
                if (proof.get('source') == source and proof.get('generation') == run.get('environment_generation')
                        and proof.get('container_id') == environment['container_id']):
                    recorded_version = _normalize_claude_code_version(proof.get('version'), 'execution.claude_code_version')
                    if recorded_version:
                        break
    with _db_lock:
        conn = get_db()
        try:
            with conn:
                row = conn.execute(
                    "SELECT claude_code_version, claude_code_version_source, account_id FROM runs WHERE id=?",
                    (run["id"],),
                ).fetchone()
                if not row:
                    raise ValueError(f"运行 {run['id']} 不存在")
                version = _normalize_claude_code_version(
                    row["claude_code_version"],
                    "run.claude_code_version",
                )
                if not version:
                    # 历史行没有快照时只补写一次，避免后续页面配置变化再次影响该会话。
                    account = conn.execute("SELECT * FROM accounts WHERE id=?", (row["account_id"],)).fetchone()
                    if recorded_version:
                        version, source = recorded_version, 'legacy-execution'
                    else:
                        version, source = _resolve_account_cli_version(dict(account) if account else {})
                        source = "legacy-" + source
                    conn.execute(
                        "UPDATE runs SET claude_code_version=?, claude_code_version_source=? "
                        "WHERE id=? AND (claude_code_version IS NULL OR trim(claude_code_version)='')",
                        (version, source, run["id"]),
                    )
                    run["claude_code_version_source"] = source
                else:
                    run["claude_code_version_source"] = row["claude_code_version_source"]
        finally:
            conn.close()
    run["claude_code_version"] = version
    return version


def _resolve_run_claude_effort_level(value: Optional[str]) -> str:
    """
    解析 run 已保存的思考预算，兼容缺少快照的旧内部调用。

    :param value: run 或调度 payload 中的思考预算快照
    :return: 规范化后的快照；空值时返回 `.env` 默认预算
    """
    return (
        _normalize_claude_effort_level(value, "run.claude_effort_level")
        or CLAUDE_CODE_EFFORT_LEVEL
    )


def _ensure_run_claude_effort_level(run: dict) -> str:
    """
    确保历史 run 在继续对话前拥有稳定的思考预算快照。

    :param run: `runs` 表行字典
    :return: 已存在或刚补写的思考预算快照
    """
    effort_level = _normalize_claude_effort_level(
        run.get("claude_effort_level"),
        "run.claude_effort_level",
    )
    if effort_level:
        return effort_level

    fallback_effort_level = CLAUDE_CODE_EFFORT_LEVEL
    with _db_lock:
        conn = get_db()
        try:
            with conn:
                row = conn.execute(
                    "SELECT claude_effort_level FROM runs WHERE id=?",
                    (run["id"],),
                ).fetchone()
                if not row:
                    raise ValueError(f"运行 {run['id']} 不存在")
                effort_level = _normalize_claude_effort_level(
                    row["claude_effort_level"],
                    "run.claude_effort_level",
                )
                if not effort_level:
                    # 旧版继续会话固定使用 .env；历史行因此只按该值补写一次。
                    effort_level = fallback_effort_level
                    conn.execute(
                        "UPDATE runs SET claude_effort_level=? "
                        "WHERE id=? AND claude_effort_level IS NULL",
                        (effort_level, run["id"]),
                    )
        finally:
            conn.close()
    run["claude_effort_level"] = effort_level
    return effort_level


def save_runtime_claude_code_version_setting(value: Optional[str]) -> Optional[str]:
    """
    保存或清除 WebUI Claude Code 版本覆盖值。

    :param value: 用户提交的版本号；空值表示清除覆盖并回退到 `.env`
    :return: 保存后的版本号；清除覆盖时返回 None
    """
    try:
        version = _normalize_claude_code_version(value, "claude_code_version")
    except ValueError as e:
        raise HTTPException(400, str(e))

    with _db_lock:
        conn = get_db()
        try:
            with conn:
                if version is None:
                    conn.execute(
                        "DELETE FROM app_settings WHERE key=?",
                        (_RUNTIME_CLAUDE_CODE_VERSION_SETTING_KEY,),
                    )
                    return None
                conn.execute(
                    "INSERT INTO app_settings(key, value, updated_at) VALUES(?,?,julianday('now')) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=julianday('now')",
                    (_RUNTIME_CLAUDE_CODE_VERSION_SETTING_KEY, version),
                )
                return version
        finally:
            conn.close()


TopicPromptMode = Literal["natural", "canonical"]
CapturePermissionMode = Literal[
    "manual",
    "acceptEdits",
    "plan",
    "auto",
    "dontAsk",
    "bypassPermissions",
]
_CAPTURE_PERMISSION_MODES = (
    "manual",
    "acceptEdits",
    "plan",
    "auto",
    "dontAsk",
    "bypassPermissions",
)


def _resolve_capture_permission_mode(value: Optional[str]) -> str:
    """
    解析抓包 run 保存的权限模式，兼容没有该快照的历史记录。

    :param value: API、调度 payload 或 runs 行中的权限模式
    :return: Claude Code CLI 支持的规范权限模式
    """
    mode = value.strip() if isinstance(value, str) else ""
    if not mode:
        return "bypassPermissions"
    if mode not in _CAPTURE_PERMISSION_MODES:
        raise ValueError(
            "capture permission mode 无效：只允许 manual, acceptEdits, plan, "
            "auto, dontAsk, bypassPermissions"
        )
    return mode

_NATURAL_TOPIC_PROMPT_CANDIDATE_COUNT = 12
_NATURAL_TOPIC_PROMPT_HISTORY_LIMIT = 64
_NATURAL_TOPIC_PROMPT_NGRAM_SIZE = 4

_NATURAL_TOPIC_PROMPT_STYLE_KEYWORDS = (
    ("data_ai", ("AI Applications", "AI Agents", "Data Visualization", "Data Operations", "Dashboard")),
    ("engineering", ("Writing and Document Workbenches", "Rule-Based Workflow Workbenches")),
    ("creative", ("Games", "Content Creation", "Education", "Creative", "Creativity")),
    (
        "product",
        ("Web", "Browser Extensions", "Collaboration", "Business", "Industry", "Team Knowledge", "Community", "Recordkeeping"),
    ),
    (
        "engineering",
        ("Command-Line", "Automation", "Developer Tools", "Hardware", "Edge", "Security", "Operations"),
    ),
)

_NATURAL_TOPIC_PROMPT_STYLE_OPENERS = {
    "engineering": (
        "I want to build {title}, a tool in the {category} category.",
        "Please implement {title} as a {category} project.",
        "I need a practical {category} project called {title}.",
        "Start with a usable version of {title} for the {category} space.",
    ),
    "product": (
        "I want to turn a {category} idea into a product called {title}.",
        "Please build the first version of {title} for the {category} space.",
        "The product requirement is {title}, aimed at a {category} use case.",
        "Create an initial release of {title}, positioned as a {category} product.",
    ),
    "data_ai": (
        "Build {title} for data or intelligent processing in the {category} space.",
        "The data project for this task is {title}, in the {category} category.",
        "Implement the core workflow for the {category} project {title}.",
        "Create a {category} project named {title}.",
    ),
    "creative": (
        "Build an interactive version of {title} in the {category} category.",
        "Turn the {category} idea {title} into a working project.",
        "Create a small {category} project called {title}.",
        "Implement {title} as a demonstrable {category} experience.",
    ),
    "generic": (
        "I want to implement {title}, in the {category} category.",
        "The project for this task is {title}, which belongs to {category}.",
        "Please turn this requirement into a working project: {title} ({category}).",
        "Start with a complete first version of {title} for the {category} use case.",
    ),
}

_NATURAL_TOPIC_PROMPT_REQUIREMENTS = (
    "The main problem to solve is: {description}",
    "The core requirement is: {description}",
    "It should cover the following workflow: {description}",
    "The requested capabilities are: {description}",
    "The requirement can be summarized as follows: {description}",
)

_NATURAL_TOPIC_PROMPT_DELIVERIES = (
    "Implement the core workflow in the current workspace and deliver a runnable first version.",
    "Write the code in the existing directory and make the primary workflow usable end to end.",
    "Complete a version in this workspace that can be launched and demonstrated.",
    "Deliver a working first version that runs in the current project.",
    "Build a runnable version in the current directory, prioritizing a complete core workflow.",
)

_NATURAL_TOPIC_PROMPT_REPORTS = (
    "When finished, include the launch command, the scenarios you verified, and the trade-offs used to control scope.",
    "Explain how to run it, which inputs and outputs you tested, and which capabilities were intentionally deferred.",
    "Describe the run steps, validation results, and the key implementation trade-offs in the final report.",
    "Provide usage commands and test results, and explain what the first version leaves out.",
    "After completing it, state how to launch it, which paths you checked, and how you kept the scope manageable.",
)

_NATURAL_TOPIC_PROMPT_LAYOUTS = (
    "{opening}\n\n{requirement}\n\n{delivery} {report}",
    "{requirement}\n\n{opening}\n\n{delivery}\n{report}",
    "{opening} {requirement}\n\n{delivery}\n\n{report}",
    "{opening}\n{requirement}\n\n{delivery}\n\n{report}",
    "{opening}\n\n{requirement} {delivery}\n\n{report}",
)


def _topic_prompt_values(topic: dict) -> tuple[str, str, str]:
    """
    读取生成 prompt 使用的标准 topic 字段。

    :param topic: topic 行字典
    :return: `(title, category, description)`
    """
    title = str(topic["title"]).strip()
    category = str(topic.get("category") or "Uncategorized").strip()
    description = str(topic.get("description") or "").strip()
    return title, category, description


def _topic_prompt_style(category: str) -> str:
    """
    把题库分类映射到自然 prompt 的表达风格。

    :param category: topic 分类
    :return: 已定义的风格名称；未命中时返回 `generic`
    """
    for style, keywords in _NATURAL_TOPIC_PROMPT_STYLE_KEYWORDS:
        if any(keyword.casefold() in category.casefold() for keyword in keywords):
            return style
    return "generic"


def _build_natural_topic_prompt_candidates(topic: dict) -> list[str]:
    """
    从独立片段组合出一组语义等价的自然 prompt 候选。

    :param topic: topic 行字典
    :return: 不重复的自然 prompt 候选列表
    """
    title, category, description = _topic_prompt_values(topic)
    openers = _NATURAL_TOPIC_PROMPT_STYLE_OPENERS[_topic_prompt_style(category)]
    fragment_groups = (
        openers,
        _NATURAL_TOPIC_PROMPT_REQUIREMENTS,
        _NATURAL_TOPIC_PROMPT_DELIVERIES,
        _NATURAL_TOPIC_PROMPT_REPORTS,
        _NATURAL_TOPIC_PROMPT_LAYOUTS,
    )
    signature_count = 1
    for group in fragment_groups:
        signature_count *= len(group)
    selected_indexes = random.sample(
        range(signature_count),
        k=min(_NATURAL_TOPIC_PROMPT_CANDIDATE_COUNT, signature_count),
    )
    candidates: list[str] = []
    for selected_index in selected_indexes:
        offsets: list[int] = []
        # 直接解码组合索引，避免每个 topic 都先构造完整的笛卡尔积。
        for group in reversed(fragment_groups):
            selected_index, offset = divmod(selected_index, len(group))
            offsets.append(offset)
        opening, requirement, delivery, report, layout = (
            group[offset]
            for group, offset in zip(fragment_groups, reversed(offsets))
        )
        candidates.append(layout.format(
            opening=opening.format(title=title, category=category),
            requirement=requirement.format(description=description),
            delivery=delivery,
            report=report,
        ))
    return list(dict.fromkeys(candidates))


def _normalize_topic_prompt_fingerprint(prompt: str, topic: dict) -> str:
    """
    弱化 topic 专属文本，保留公共包装措辞用于相似度比较。

    :param prompt: 已生成或已持久化的 prompt
    :param topic: prompt 对应的 topic 行字典
    :return: 去除空白和标点后的归一化文本
    """
    title, category, description = _topic_prompt_values(topic)
    normalized = str(prompt)
    # 长字段先替换，避免标题同时出现在描述中时留下正文碎片。
    topic_values = sorted(
        {value for value in (description, title, category) if value},
        key=len,
        reverse=True,
    )
    for value in topic_values:
        normalized = normalized.replace(value, "topic content")
    return re.sub(r"[\W_]+", "", normalized.casefold())


def _topic_prompt_ngrams(text: str) -> frozenset[str]:
    """
    生成固定长度字符 n-gram 集合。

    :param text: 已归一化的 prompt 文本
    :return: 用于 Jaccard 比较的 n-gram 集合
    """
    if not text:
        return frozenset()
    if len(text) <= _NATURAL_TOPIC_PROMPT_NGRAM_SIZE:
        return frozenset({text})
    return frozenset(
        text[index:index + _NATURAL_TOPIC_PROMPT_NGRAM_SIZE]
        for index in range(len(text) - _NATURAL_TOPIC_PROMPT_NGRAM_SIZE + 1)
    )


def _topic_prompt_fingerprint(prompt: str, topic: dict) -> frozenset[str]:
    """
    生成已弱化 topic 正文的 prompt 指纹。

    :param prompt: prompt 文本
    :param topic: prompt 对应的 topic 行字典
    :return: 归一化后的 n-gram 集合
    """
    return _topic_prompt_ngrams(_normalize_topic_prompt_fingerprint(prompt, topic))


def _topic_prompt_similarity(
    left: frozenset[str],
    right: frozenset[str],
) -> float:
    """
    计算两个 prompt 指纹的 Jaccard 相似度。

    :param left: 左侧 prompt 指纹
    :param right: 右侧 prompt 指纹
    :return: 0 到 1 的相似度
    """
    if not left or not right:
        return 0.0
    if len(left) > len(right):
        left, right = right, left
    # 只遍历较小集合计数交集，避免每次比较都分配临时交集和并集。
    overlap = sum(1 for gram in left if gram in right)
    return overlap / (len(left) + len(right) - overlap)


def _select_low_similarity_topic_prompt(
    topic: dict,
    candidates: Sequence[str],
    recent_fingerprints: Sequence[frozenset[str]],
) -> str:
    """
    从候选中选择与近期公共措辞最不相似的一条。

    :param topic: 当前 topic 行字典
    :param candidates: 自然 prompt 候选
    :param recent_fingerprints: 近期持久化 prompt 的指纹
    :return: 最大历史相似度最低的候选；平分时随机选择
    """
    if not candidates:
        raise ValueError("自然 prompt 候选不能为空")
    if not recent_fingerprints:
        return random.choice(list(candidates))
    scored: list[tuple[float, str]] = []
    for candidate in candidates:
        fingerprint = _topic_prompt_fingerprint(candidate, topic)
        max_similarity = max(
            _topic_prompt_similarity(fingerprint, recent)
            for recent in recent_fingerprints
        )
        scored.append((max_similarity, candidate))
    best_score = min(score for score, _ in scored)
    return random.choice([
        candidate
        for score, candidate in scored
        if score == best_score
    ])


def _load_recent_topic_prompt_fingerprints(
    conn: sqlite3.Connection,
    limit: int = _NATURAL_TOPIC_PROMPT_HISTORY_LIMIT,
) -> deque[frozenset[str]]:
    """
    从现有 task 与 batch item 读取近期 topic prompt 指纹。

    :param conn: 当前 SQLite 连接
    :param limit: 最大指纹数量
    :return: 从旧到新排列的固定长度指纹窗口
    """
    safe_limit = max(1, int(limit))
    rows = conn.execute(
        "SELECT prompt, title, description, category FROM ("
        "SELECT ta.prompt, tp.title, tp.description, tp.category, "
        "ta.created_at, ta.id AS source_id "
        "FROM tasks ta JOIN topics tp ON ta.topic_id=tp.id "
        "WHERE ta.batch_id IS NULL "
        "UNION ALL "
        "SELECT bi.prompt, tp.title, tp.description, tp.category, "
        "bi.created_at, bi.id AS source_id "
        "FROM task_batch_items bi JOIN topics tp ON bi.topic_id=tp.id"
        ") recent ORDER BY created_at DESC, source_id DESC LIMIT ?",
        (safe_limit,),
    ).fetchall()
    fingerprints: deque[frozenset[str]] = deque(maxlen=safe_limit)
    for row in reversed(rows):
        fingerprints.append(_topic_prompt_fingerprint(
            row["prompt"],
            {
                "title": row["title"],
                "description": row["description"],
                "category": row["category"],
            },
        ))
    return fingerprints


def build_topic_prompt(
    topic: dict,
    mode: TopicPromptMode = "natural",
    recent_fingerprints: Optional[Sequence[frozenset[str]]] = None,
) -> str:
    """
    按 topic 和表达模式生成默认 Claude prompt。

    :param topic: topic 行字典
    :param mode: `natural` 随机选择自然表达，`canonical` 使用稳定规范模板
    :param recent_fingerprints: 近期 prompt 指纹；仅用于自然模式降低重复措辞
    :return: 默认 prompt 文本
    """
    title, category, description = _topic_prompt_values(topic)
    if mode == "canonical":
        return (
            f"Topic: {title}\n"
            f"Category: {category}\n"
            f"Description: {description}\n\n"
            "Implement a runnable MVP in the current directory.\n"
            "When finished, explain how to launch it, how you validated it, and the main trade-offs."
        )
    if mode != "natural":
        raise ValueError(f"不支持的 topic prompt 模式：{mode}")
    candidates = _build_natural_topic_prompt_candidates(topic)
    return _select_low_similarity_topic_prompt(
        topic,
        candidates,
        recent_fingerprints or (),
    )


def _resolve_topic_prompt(
    topic: dict,
    prompt_override: Optional[str],
    mode: TopicPromptMode,
    recent_fingerprints: Optional[Sequence[frozenset[str]]] = None,
) -> str:
    """
    解析任务最终使用的 prompt，自定义文本始终优先。

    :param topic: topic 行字典
    :param prompt_override: 用户提交的完整 prompt 覆盖
    :param mode: 未覆盖时使用的默认 prompt 表达模式
    :param recent_fingerprints: 近期 prompt 指纹；仅在默认自然模式下使用
    :return: 应持久化并下发给 worker 的最终 prompt
    """
    return prompt_override or build_topic_prompt(topic, mode, recent_fingerprints)


def _topic_followup_candidates(topic: dict, prompt_override: Optional[str], mode: TopicPromptMode) -> str:
    """与初始需求同时冻结自然模式补充，保留规范和自定义输入的单轮语义。

    :param topic: 原题库数据库行。
    :param prompt_override: 用户完整覆盖文本。
    :param mode: 初始题面表达模式。
    :return: 零至两条候选的规范 JSON。
    """
    if mode != "natural" or prompt_override:
        return "[]"
    return encode_followups(decode_followups(topic.get("followups_json")))


def _should_load_topic_prompt_history(
    prompt_override: Optional[str],
    mode: TopicPromptMode,
) -> bool:
    """
    判断当前请求是否需要读取近期自然 prompt 指纹。

    :param prompt_override: 用户提交的完整 prompt 覆盖
    :param mode: 未覆盖时使用的默认 prompt 表达模式
    :return: 仅默认自然模式返回 True
    """
    return not prompt_override and mode == "natural"


def normalize_claude_model_override(value: Optional[str]) -> Optional[str]:
    """
    规范化抓包 run 的一次性 Claude 模型覆盖。

    :param value: 用户提交的模型名或别名
    :return: trim 后的模型名；空值返回 None
    """
    try:
        return _normalize_claude_model_name(value, "model_override")
    except ValueError as e:
        raise HTTPException(400, str(e))


def _usage_window(value: object) -> Optional[dict]:
    """
    读取 usage 窗口对象，避免上游返回 null / 字符串时前端拿到不稳定结构。

    :param value: 原始 usage 窗口值
    :return: 合法窗口 dict；非法时返回 None
    """
    return value if isinstance(value, dict) else None


def _scoped_weekly_usage_window(usage: dict, model_name: str) -> Optional[dict]:
    """
    从新版 usage `limits` 数组里提取指定模型的周用量窗口。

    :param usage: OAuth usage API 返回对象
    :param model_name: `scope.model.display_name` 里的模型展示名
    :return: `{utilization, resets_at}` 窗口；未命中时返回 None
    """
    limits = usage.get("limits")
    if not isinstance(limits, list):
        return None
    expected = model_name.casefold()
    for item in limits:
        if not isinstance(item, dict):
            continue
        scope = item.get("scope")
        model = scope.get("model") if isinstance(scope, dict) else None
        if not isinstance(model, dict):
            continue
        display_name = model.get("display_name")
        model_id = model.get("id")
        matches_name = isinstance(display_name, str) and display_name.casefold() == expected
        matches_id = isinstance(model_id, str) and expected in model_id.casefold()
        if not (matches_name or matches_id):
            continue
        kind = item.get("kind")
        group = item.get("group")
        if kind != "weekly_scoped" and group != "weekly":
            continue
        percent = item.get("percent")
        if not isinstance(percent, (int, float)):
            continue
        reset_at = item.get("resets_at")
        return {
            "utilization": percent,
            "resets_at": reset_at if isinstance(reset_at, str) else None,
        }
    return None


def _usage_window_with_scoped_fallback(usage: dict, key: str, model_name: str) -> Optional[dict]:
    """
    优先读取顶层窗口，缺失时从 `limits` scoped 结构回填。

    :param usage: OAuth usage API 返回对象
    :param key: 顶层窗口字段名
    :param model_name: scoped limit 里的模型展示名
    :return: 前端可展示的用量窗口
    """
    return _usage_window(usage.get(key)) or _scoped_weekly_usage_window(usage, model_name)


def _format_quota_result(raw: dict) -> dict:
    """
    把 OAuth usage API 原始 JSON 转成前端稳定字段。

    :param raw: OAuth usage API 返回对象，或 worker 探测错误对象
    :return: 额度展示对象
    """
    if not isinstance(raw, dict):
        return {
            "ok": False,
            "message": "usage unavailable",
            "five_hour": None,
            "seven_day": None,
            "seven_day_sonnet": None,
            "seven_day_fable": None,
            "raw": raw,
        }
    usage = raw.get("usage") if isinstance(raw.get("usage"), dict) else raw
    if not isinstance(usage, dict):
        return {
            "ok": False,
            "message": raw.get("error") if isinstance(raw, dict) else "usage unavailable",
            "five_hour": None,
            "seven_day": None,
            "seven_day_sonnet": None,
            "seven_day_fable": None,
            "raw": raw,
        }
    if raw.get("error"):
        message = str(raw.get("error"))
        retry_after = raw.get("retry_after_sec")
        if isinstance(retry_after, int) and retry_after > 0:
            message = f"{message}；请等待约 {retry_after}s 后再查"
        return {
            "ok": False,
            "message": message,
            "five_hour": None,
            "seven_day": None,
            "seven_day_sonnet": None,
            "seven_day_fable": None,
            "raw": raw,
        }
    five_hour = _usage_window(usage.get("five_hour"))
    seven_day = _usage_window(usage.get("seven_day"))
    return {
        "ok": bool(five_hour or seven_day),
        "message": "" if five_hour or seven_day else "usage API 未返回 5h/7d 额度窗口",
        "five_hour": five_hour,
        "seven_day": seven_day,
        "seven_day_sonnet": _usage_window(usage.get("seven_day_sonnet")),
        "seven_day_fable": _usage_window_with_scoped_fallback(usage, "seven_day_fable", "Fable"),
        "raw": raw,
    }


def _quota_account_error(result: dict) -> str | None:
    """从手动额度失败的结构化错误中识别明确永久账号状态。

    :param result: 既有标准化查询结果，包含原始 error/status
    :return: account_on_hold、invalid_grant 或 None；普通状态码不推断封禁
    """
    raw = result.get("raw")
    if result.get("ok") or not isinstance(raw, dict):
        return None
    status = raw.get("status")
    if status is not None and (type(status) is not int or not 400 <= status < 500 or status == 429):
        return None
    error = raw.get("error")
    if isinstance(error, str) and error.startswith("HTTP "):
        try:
            body = json.loads(error.partition(": ")[2])
            error = body.get("error") if isinstance(body, dict) else None
        except ValueError:
            return None
    code = (error.get("code") or error.get("type")) if isinstance(error, dict) else error
    return code if code in ("account_on_hold", "invalid_grant") else None


# ============== 账号指纹派生 ==============
# 让 Anthropic 端遥测看到的设备画像满足:同账号跨 run 一致 / 跨账号不同。
# 派生纯函数 stateless,同名输入必出同结果;输入由 _ACC_NAME_RE 收紧字符集
# 后再传入,所以这里不再二次校验。
#
# 候选池规模(锁定):TZ 10 × LANG 5 = 50 组合,足够覆盖 <50 账号场景。
# 刻意排除:
#   - LANG: zh_CN.UTF-8 —— 出口 IP 已偏中文区,locale 再叠中文 = 关联信号放大
#   - TZ:  Asia/Shanghai —— 同上,时区与 IP 相关性会让差异化失效
# 详见 .trellis/tasks/05-25-account-env-fingerprint-isolation/design.md §2
_TZ_POOL = [
    "Asia/Tokyo", "Asia/Singapore", "Asia/Seoul",
    "Australia/Sydney", "Europe/London", "Europe/Berlin", "Europe/Paris",
    "America/Los_Angeles", "America/New_York", "America/Chicago",
]
_ACCOUNT_TIMEZONES = ["UTC", *_TZ_POOL]
_LANG_POOL = [
    "en_US.UTF-8", "ja_JP.UTF-8", "ko_KR.UTF-8",
    "de_DE.UTF-8", "fr_FR.UTF-8",
]
# Docker mem_limit 池(给 worker 容器),刻意避开 2g 防止 compile/test 重题 OOM
# 走 cgroup 后 Node 的 process.constrainedMemory() / os.totalmem() 都会读到此值
_MEM_POOL = ["4g", "8g", "16g", "32g"]


def derive_fingerprint(account_name: str) -> dict[str, str]:
    """
    按账号名 sha256 派生稳定的环境指纹。

    :param account_name: 账号名(调用前已被 _ACC_NAME_RE 校验)
    :return: dict 包含 hostname / mac / tz / lang / machine_id / mem
             - hostname: "vb-<8 hex>",11 字符,符合 Docker hostname / DNS label
             - mac: "02:xx:xx:xx:xx:xx",高位 0x02 = 本地管理 + individual
             - tz: IANA 时区名(_TZ_POOL 之一)
             - lang: locale 字符串(_LANG_POOL 之一)
             - machine_id: 32 位小写 hex,写入容器内 /etc/machine-id
             - mem: Docker mem_limit 字符串("4g"/"8g"/"16g"/"32g"),让 cgroup
                    层面 Node 读到的 totalmem / constrainedMemory 按账号差异化
    """
    digest = hashlib.sha256(account_name.encode("utf-8")).digest()
    # hostname / MAC 用 seed[0:4] / seed[1:6] 故意 1 字节重叠 —— 视觉弱关联,
    # 但不会造成熵冲突(两者各自取的独立字节组合空间仍 > 2^32)
    hostname = "vb-" + digest[0:4].hex()
    mac_bytes = bytes([0x02]) + digest[1:6]
    mac = ":".join(f"{b:02x}" for b in mac_bytes)
    return {
        "hostname": hostname,
        "mac": mac,
        "tz": _TZ_POOL[digest[6] % len(_TZ_POOL)],
        "lang": _LANG_POOL[digest[7] % len(_LANG_POOL)],
        "machine_id": digest.hex()[:32],
        "mem": _MEM_POOL[digest[8] % len(_MEM_POOL)],
    }


def _normalize_account_timezone(value: Optional[str]) -> Optional[str]:
    """
    规范化账号显式时区，空值表示沿用账号名派生。

    :param value: 前端或 DB 传入的时区值
    :return: 允许列表内的 IANA 时区名；空值返回 None
    """
    if value is None:
        return None
    timezone = value.strip()
    if not timezone:
        return None
    if timezone not in _ACCOUNT_TIMEZONES:
        raise ValueError(
            "invalid account timezone: must be one of "
            + ", ".join(_ACCOUNT_TIMEZONES)
        )
    return timezone


def _effective_account_timezone(
    account_or_name: dict | str,
    explicit_timezone: Optional[str] = None,
) -> str:
    """
    计算账号实际用于 worker 环境变量的时区。

    :param account_or_name: accounts 表行字典或账号名
    :param explicit_timezone: 临时显式时区；None 时读取账号行 `timezone`
    :return: v3 已固化时区、首次默认或旧模式派生时区
    """
    if isinstance(account_or_name, str):
        account_name = account_or_name
        timezone = explicit_timezone
    else:
        account_name = str(account_or_name["name"])
        timezone = (
            explicit_timezone
            if explicit_timezone is not None
            else account_or_name.get("timezone")
        )
    normalized = _normalize_account_timezone(timezone)
    if account_runtime:
        # 页面和旧 Runner 的准备阶段只读已有记录，不能为展示创建新环境。
        connection = account_runtime.database()
        try:
            account_id = account_or_name.get("id") if isinstance(account_or_name, dict) else None
            row = connection.execute("SELECT fingerprint_json FROM account_environments WHERE account_id=? OR name=?",
                (account_id, account_name)).fetchone()
        finally:
            connection.close()
        return AccountRuntime.execution_environment(dict(row))["TZ"] if row else normalized or V3_DEFAULT_TIMEZONE
    return normalized or derive_fingerprint(account_name)["tz"]


def _account_run_window(account: dict, *, public: bool = False, zone: Optional[str] = None) -> dict:
    """读取账号当地窗口，未启用的执行快速路径不查询环境或申请资源。

    :param account: 最新账号行。
    :param public: 是否包含时钟和完整公开配置。
    :param zone: 页面已有的有效时区，避免重复读取。
    :return: 准入、下次边界和公开提示；损坏配置拒绝新执行。
    """
    try:
        raw = account.get("run_window_json")
        configuration = normalize_run_window(json.loads(raw) if raw is not None else None)
        if not public and (not account_runtime or not configuration["enabled"]):
            return {"enabled": False, "allowed": True, "next_open_at": None, "message": "未限制运行时段"}
        return run_window_snapshot(configuration, zone or _effective_account_timezone(account), time.time())
    except (ValueError, TypeError, ZoneInfoNotFoundError):
        return {"enabled": True, "allowed": False, "timezone": zone or account.get("timezone"),
            "server_now": time.time(), "local_time": None, "next_open_at": None, "next_close_at": None,
            "config": None, "message": "运行时段配置或时区无效，请检查账号设置"}


def _window_message(policy: dict) -> str:
    """生成明确的当地休息提示，不把时间等待误记为额度耗尽。

    :param policy: 已计算的公开窗口摘要。
    :return: 用户可见消息。
    """
    opening = policy.get("next_open_at")
    if opening:
        local = datetime.fromtimestamp(opening, timezone.utc).astimezone(ZoneInfo(policy["timezone"]))
        return f"{policy['message']}；下次开放：{local:%Y-%m-%d %H:%M}（{policy['timezone']}）"
    return policy["message"]


def _wait_sidecar_ready(client: "docker.DockerClient", sidecar_id: str) -> None:
    """
    等 sidecar 自己的透明代理与通用 DNS resolver 就绪。

    :param client: Docker client
    :param sidecar_id: sidecar 容器 ID
    :return: None
    """
    deadline = time.monotonic() + SIDECAR_READY_TIMEOUT
    last_output = ""
    while time.monotonic() < deadline:
        try:
            ex = client.api.exec_create(
                sidecar_id,
                [
                    "sh",
                    "-lc",
                    (
                        "if [ -f /tmp/sidecar-ready ]; then exit 0; fi; "
                        f"if {_SIDECAR_DNS_READY_SH}; then exit 0; fi; "
                        "tail -30 /var/log/unbound.log 2>/dev/null || true; "
                        "tail -30 /var/log/mitmdump.log 2>/dev/null || true; "
                        "exit 1"
                    ),
                ],
                stdout=True,
                stderr=True,
                environment={"DNS_READY_HOST": DNS_READY_HOST},
            )
            raw = client.api.exec_start(ex["Id"])
            inspected = client.api.exec_inspect(ex["Id"])
            last_output = raw.decode("utf-8", errors="replace").strip()
            if inspected.get("ExitCode") == 0:
                return
        except Exception as exc:
            last_output = str(exc)
        time.sleep(1)
    raise RuntimeError(
        f"sidecar network/DNS not ready after {int(SIDECAR_READY_TIMEOUT)}s: "
        f"{last_output[-1000:]}"
    )

# ============== 被动额度状态 ==============
def _quota_identity(account: dict) -> str:
    """读取稳定账号身份；不把轮换中的 AT/RT 当成新账号。"""
    identity = {"account_id": int(account["id"]), "binding": account.get("cc2api_account_id")}
    try:
        top = json.loads((PROFILES_DIR / account["name"] / ".claude.json").read_text())
        oauth = top.get("oauthAccount") or {}
        if not oauth.get("accountUuid"):
            raise ValueError("账号身份暂不可读")
        identity.update(uuid=oauth.get("accountUuid"), org=oauth.get("organizationUuid"))
    except (OSError, ValueError, AttributeError):
        # 临时文件不可读时沿用同一绑定的已知身份，不能意外清空耗尽证据。
        conn = get_db()
        try:
            row = conn.execute("SELECT identity FROM account_quota_states WHERE account_id=?",
                               (account["id"],)).fetchone()
            previous = json.loads(row["identity"]) if row else {}
            if all(previous.get(key) == value for key, value in identity.items()):
                return row["identity"] if row else json.dumps(identity, sort_keys=True)
        finally:
            conn.close()
    return json.dumps(identity, sort_keys=True)


def _write_quota_json(path: Path, payload: dict) -> None:
    """原子发布内部额度文件，目录挂载使替换后的文件对子容器可见。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f".{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


class QuotaGuard:
    """
    消费真实响应并维护额度门禁，v3 自动执行只读取本地被动观察。

    :param runner: 既有容器运行器
    """

    _LEGACY_REJECTION_HINT = "。可在任务账号查询额度核实"

    def __init__(self, runner: Runner) -> None:
        """
        初始化消费锁与后台停止信号。

        :param runner: 既有运行器，仅用于恢复收口
        :return: None
        """
        self.runner = runner
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.remote_api = None

    def snapshot(self, account: dict) -> dict:
        """
        读取被动状态及当前等待判定。

        :param account: 账号行
        :return: 不含凭据的额度摘要
        """
        identity = _quota_identity(account)
        conn = get_db()
        try:
            row = conn.execute("SELECT * FROM account_quota_states WHERE account_id=?",
                               (account["id"],)).fetchone()
            state = json.loads(row["state_json"]) if row and row["identity"] == identity else {}
            recovery_source = row["recovery_source"] if row and row["identity"] == identity else None
        finally:
            conn.close()
        decision = quota_decision(state, time.time())
        if state.get("account_error"):
            decision.update(blocked=True, retry_ready=False, resume_at=None, exhausted=[],
                            message=f"{state['account_error']}：账号异常，需重新授权或人工核实")
        elif decision["blocked"] and any(
                window.get("rejected") and not window.get("upstream_status")
                and type(window.get("utilization")) in (int, float) and window["utilization"] < 100
                for window in (state["windows"][key] for key in decision["exhausted"])):
            decision["message"] += self._LEGACY_REJECTION_HINT
        return {**state, **decision, "source": state.get("source") or "passive", "identity": identity,
                "recovery_source": recovery_source, "known": bool(state.get("windows"))}

    def policy_snapshot(
        self,
        account: dict,
        workload: Literal["normal", "warmup"],
        source: Optional[str] = None,
        *,
        quota_state: Optional[dict] = None,
    ) -> dict:
        """读取普通任务或养号使用的账号级阈值判定。

        :param account: 当前账号及身份
        :param workload: `normal` 普通任务或 `warmup` 养号
        :param source: 实际启动来源；页面/触发检查不指定来源
        :param quota_state: 发布时复用的共用额度快照；省略时读取当前事实
        :return: 阈值判定；养号结果还包含内部持久许可
        """
        if workload not in ("normal", "warmup"):
            raise ValueError(f"不支持的额度策略工作负载：{workload}")
        state = self.snapshot(account) if quota_state is None else quota_state
        conn = get_db()
        try:
            row = conn.execute("SELECT warmup_quota_5h_limit_percent,warmup_quota_7d_limit_percent "
                               "FROM accounts WHERE id=?", (account["id"],)).fetchone()
            record = conn.execute("SELECT * FROM warmup_quota_admissions WHERE account_id=? AND identity=?",
                                  (account["id"], state["identity"])).fetchone()
        finally:
            conn.close()
        limits = {
            "five_hour": row["warmup_quota_5h_limit_percent"] if row else None,
            "seven_day": row["warmup_quota_7d_limit_percent"] if row else None,
        }
        return self._policy_decision(
            state,
            limits,
            workload,
            source,
            dict(record) if record else None,
        )

    def policy_snapshots(
        self,
        account: dict,
        *,
        quota_state: Optional[dict] = None,
    ) -> dict[str, dict]:
        """从同一额度、配置和许可快照生成普通任务与养号判定。

        :param account: 当前账号及身份
        :param quota_state: 可选的共用额度快照；省略时读取一次当前事实
        :return: 包含 `normal` 和 `warmup` 的判定字典
        """
        state = self.snapshot(account) if quota_state is None else quota_state
        conn = get_db()
        try:
            row = conn.execute(
                "SELECT warmup_quota_5h_limit_percent,warmup_quota_7d_limit_percent "
                "FROM accounts WHERE id=?",
                (account["id"],),
            ).fetchone()
            record = conn.execute(
                "SELECT * FROM warmup_quota_admissions WHERE account_id=? AND identity=?",
                (account["id"], state["identity"]),
            ).fetchone()
        finally:
            conn.close()
        limits = {
            "five_hour": row["warmup_quota_5h_limit_percent"] if row else None,
            "seven_day": row["warmup_quota_7d_limit_percent"] if row else None,
        }
        admission = dict(record) if record else None
        return {
            workload: self._policy_decision(
                state,
                limits,
                workload,
                admission=admission,
            )
            for workload in ("normal", "warmup")
        }

    def _policy_decision(
        self,
        state: dict,
        limits: dict,
        workload: Literal["normal", "warmup"],
        source: Optional[str] = None,
        admission: Optional[dict] = None,
    ) -> dict:
        """基于已固定事实计算单个工作负载的阈值判定。

        :param state: 同一账号身份的额度快照
        :param limits: 同一时点读取的 5h/7d 阈值
        :param workload: `normal` 普通任务或 `warmup` 养号
        :param source: 实际启动来源；页面摘要不指定
        :param admission: 同一时点读取的养号单次许可
        :return: 指定工作负载的阈值判定
        """
        decision = (passive_recovery_decision(state, limits, time.time()) if account_runtime
            else warmup_quota_decision(state, limits, time.time()))
        if account_runtime:
            # 已命中阈值的旧窗口到期后，只让一个已有执行更新；首次未知不制造人工查询门禁。
            used = decision["sample_required"] and warmup_sample_used(decision, admission)
            label = "普通任务" if workload == "normal" else "养号"
            decision.update(admission=admission, sample_used=bool(used),
                blocked=bool(decision["hit"]) or bool(used and (source is None or admission["source"] != source)),
                refresh_retry_at=None)
            if decision["hit"]:
                names = " / ".join("5h" if key == "five_hour" else "7d" for key in decision["hit"])
                decision["message"] = f"{names} 已用达到阈值，{label}等待窗口重置或被动额度更新"
            elif used:
                decision.update(resume_at=None, message="本窗口的正常恢复机会已使用，等待被动额度更新；可手动核实")
            elif decision["unknown"]:
                decision.update(resume_at=None, message="额度未知，将从正常任务响应更新")
            else:
                decision["message"] = ""
            return decision
        if workload == "normal":
            decision.update(admission=None, sample_used=False)
            if not decision["enabled"]:
                return decision
            if decision["hit"]:
                names = " / ".join(
                    "5h" if key == "five_hour" else "7d"
                    for key in decision["hit"]
                )
                decision["message"] = f"{names} 已用达到任务阈值，普通任务等待额度更新"
            elif decision["sample_required"]:
                # 普通任务不能借用养号的一次正式请求机会，否则门禁本身仍会产生消费。
                decision.update(
                    blocked=True,
                    resume_at=None,
                    message="任务额度未知或窗口已到期，请先手动查询额度",
                )
            return decision
        used = decision["sample_required"] and warmup_sample_used(decision, admission)
        decision.update(admission=admission, sample_used=bool(used))
        if used and (source is None or admission["source"] != source):
            decision.update(blocked=True, resume_at=None,
                            message="养号单次额度更新机会已使用，等待新的真实额度或调整阈值")
        return decision

    def warmup_snapshot(
        self,
        account: dict,
        source: Optional[str] = None,
        *,
        quota_state: Optional[dict] = None,
    ) -> dict:
        """兼容读取养号阈值和单次正式请求机会。

        :param account: 当前账号及身份
        :param source: 实际启动来源；页面/触发检查不指定来源
        :param quota_state: 发布时复用的共用额度快照；省略时读取当前事实
        :return: 养号判定及内部持久许可
        """
        return self.policy_snapshot(
            account,
            "warmup",
            source,
            quota_state=quota_state,
        )

    def _admit_warmup(self, account: dict, source: str, workload: Optional[str] = "warmup") -> bool:
        """复用持久许可认领正式执行更新；v3 普通任务与养号共享恢复机会。"""
        decision = self.policy_snapshot(account, workload or "normal", source)
        if workload is None and account_runtime:
            # 续聊／抓包忽略百分比阈值，但不能绕过共同耗尽的持久单次恢复。
            decision = self._policy_decision(self.snapshot(account),
                {"five_hour": None, "seven_day": None}, "normal", source, decision["admission"])
        if decision["blocked"]:
            return False
        if not decision["sample_required"] or decision["sample_used"]:
            return True
        identity = _quota_identity(account)
        with _db_lock:
            conn = get_db()
            try:
                with conn:
                    conn.execute("INSERT INTO warmup_quota_admissions(account_id,identity,policy_key,window_key,source,created_at) "
                                 "VALUES(?,?,?,?,?,?) ON CONFLICT(account_id) DO UPDATE SET identity=excluded.identity,"
                                 "policy_key=excluded.policy_key,window_key=excluded.window_key,source=excluded.source,created_at=excluded.created_at",
                                 (account["id"], identity, decision["policy_key"], decision["window_key"], source, time.time()))
            finally:
                conn.close()
        return True

    def _publish(self, account: dict) -> dict:
        """发布最新门禁和本地 AT 哈希；此文件不进入 API 响应。"""
        # 配置入口也会发布；读取到替换文件必须串行，防止旧快照覆盖新响应。
        with self._lock:
            snapshot = self.snapshot(account)
            path = BENCH_DATA / "quota" / str(account["id"]) / "state.json"
            hashes = set()
            try:
                previous = json.loads(path.read_text())
                if previous.get("identity") == snapshot["identity"]:
                    hashes.update(previous.get("token_hashes", []))
            except (OSError, ValueError):
                pass
            try:
                credentials = json.loads((PROFILES_DIR / account["name"] / ".credentials.json").read_text())
                token = (credentials.get("claudeAiOauth") or {}).get("accessToken")
                if isinstance(token, str) and token:
                    hashes.add(hashlib.sha256(token.encode()).hexdigest())
            except (OSError, ValueError, AttributeError):
                pass
            policies = self.policy_snapshots(account, quota_state=snapshot)
            _write_quota_json(path, {
                **snapshot,
                "token_hashes": sorted(hashes),
                "quota_policy": policies["normal"],
                "warmup_quota": policies["warmup"],
            })
            return snapshot

    def admit(
        self,
        account: dict,
        source: str,
        warmup: bool = False,
        workload: Optional[Literal["normal", "warmup"]] = None,
    ) -> bool:
        """
        认领启动机会；到期只放行一个已有正常执行，等待其真实响应。

        :param account: 锁内重读的账号行
        :param source: 执行来源及代次
        :param warmup: 兼容旧调用的养号标记
        :param workload: `normal` 检查普通任务阈值，`warmup` 检查养号阈值，None 只检查共同额度
        :return: 是否可以创建正式 worker
        """
        effective_workload = workload or ("warmup" if warmup else None)
        self.consume(account)
        with self._lock:
            snapshot = self.snapshot(account)
            if snapshot["blocked"]:
                self._publish(account)
                return False
            if snapshot["retry_ready"] and snapshot.get("recovery_source") not in (None, source):
                return False
            if effective_workload == "normal" and self.policy_snapshot(
                account,
                "normal",
                source,
                quota_state=snapshot,
            )["blocked"]:
                self._publish(account)
                return False
            if (account_runtime or effective_workload == "warmup") and not self._admit_warmup(account, source, effective_workload):
                self._publish(account)
                return False
            if snapshot["retry_ready"]:
                with _db_lock:
                    conn = get_db()
                    try:
                        with conn:
                            row = conn.execute("SELECT recovery_source FROM account_quota_states "
                                               "WHERE account_id=? AND identity=?",
                                               (account["id"], snapshot["identity"])).fetchone()
                            if row and row["recovery_source"] not in (None, source):
                                return False
                            conn.execute("UPDATE account_quota_states SET recovery_source=? "
                                         "WHERE account_id=? AND identity=?",
                                         (source, account["id"], snapshot["identity"]))
                    finally:
                        conn.close()
            self._publish(account)
            return True

    def release(self, account: dict, source: str, *, unstarted: bool = False) -> None:
        """
        释放恢复认领；确认未启动时退还精确来源许可，旧代次不能释放新执行。

        :param account: 执行使用的账号
        :param source: 本次执行来源
        :param unstarted: 调用者已确认未发起执行时，退还本身份与来源的持久恢复机会
        :return: None
        """
        with self._lock:
            identity = _quota_identity(account) if unstarted else None
            with _db_lock:
                conn = get_db()
                try:
                    with conn:
                        if unstarted:
                            # 关窗可能发生在凭据准备中；尚未发出的工作不能耗掉唯一恢复机会。
                            conn.execute("DELETE FROM warmup_quota_admissions WHERE account_id=? AND identity=? AND source=?",
                                         (account["id"], identity, source))
                        conn.execute("UPDATE account_quota_states SET recovery_source=NULL "
                                     "WHERE account_id=? AND recovery_source=?" + (" AND identity=?" if unstarted else ""),
                                     (account["id"], source, identity) if unstarted else (account["id"], source))
                finally:
                    conn.close()
            self._publish(account)

    def prepare(self, account: dict, source: str, flows: Path, control: Path, warmup: bool = False) -> dict:
        """
        登记观察来源并创建只读门禁挂载；不创建任何探测流量。

        :param account: 当前账号
        :param source: run/continue 及其代次
        :param flows: 本次观察所在目录
        :param control: 本次执行独立控制目录
        :param warmup: 当前执行是否为养号；只影响 Recorder 的单次请求收尾协议
        :return: sidecar 的内部环境变量
        """
        with self._lock:
            flows.mkdir(parents=True, exist_ok=True)
            control.mkdir(parents=True, exist_ok=True)
            snapshot = self._publish(account)
            sample_required = bool(
                warmup
                and self.warmup_snapshot(
                    account,
                    source,
                    quota_state=snapshot,
                )["sample_required"]
            )
            paths = [(source, flows / "passive-quota.jsonl")]
            if account_runtime:
                paths.append(("cli:" + source, flows / "cli/cli-quota.jsonl"))
            with _db_lock:
                conn = get_db()
                try:
                    with conn:
                        for observation_source, path in paths:
                            offset = path.stat().st_size if path.exists() else 0
                            conn.execute("INSERT OR IGNORE INTO quota_observation_cursors"
                                         "(source,account_id,identity,path,byte_offset) VALUES(?,?,?,?,?)",
                                         (observation_source, account["id"], snapshot["identity"], str(path), offset))
                finally:
                    conn.close()
            return {"QUOTA_SOURCE": source, "QUOTA_IDENTITY": snapshot["identity"],
                    "QUOTA_WARMUP": "1" if warmup else "0",
                    "QUOTA_SAMPLE_REQUIRED": "1" if sample_required else "0",
                    "QUOTA_STATE_FILE": "/quota-account/state.json",
                    "QUOTA_SIGNAL_FILE": "/quota-control/pause.json",
                    "QUOTA_OBSERVATIONS_FILE": "/flows/passive-quota.jsonl",
                    "QUOTA_CREDENTIALS_FILE": "/quota-credentials/.credentials.json"}

    def _observe(self, account: dict, identity: str, observation: dict,
                 cursor: Optional[tuple[dict, str, int]] = None) -> bool:
        """在同一事务消费原文件位置，保留较新窗口及人工认证核验。

        :param account: 原账号。
        :param identity: 原额度身份。
        :param observation: 实际样本。
        :param cursor: 读取时登记、实际文件身份和新字节位置。
        :return: 样本及游标是否成功提交；迟到旧读取返回 False。
        """
        with _db_lock:
            conn = get_db()
            try:
                with conn:
                    if cursor:
                        original, file_identity, offset = cursor
                        if original.get('_location') is not None:
                            location = conn.execute('SELECT b.node_id,b.revision,b.phase,e.environment_id,e.generation '
                                'FROM account_node_assignments b JOIN account_environments e ON e.account_id=b.account_id '
                                'WHERE b.account_id=?', (account['id'],)).fetchone()
                            if location is None or tuple(location) != original['_location'] or location['phase'] != 'ready':
                                return False
                        advanced = conn.execute('UPDATE quota_observation_cursors SET file_identity=?,byte_offset=? '
                            'WHERE source=? AND account_id=? AND identity=? AND path=? AND file_identity IS ? AND byte_offset=?',
                            (file_identity, offset, original['source'], account['id'], identity, original['path'],
                                original['file_identity'], original['byte_offset']))
                        if advanced.rowcount != 1:
                            return False
                    row = conn.execute("SELECT * FROM account_quota_states WHERE account_id=?",
                                       (account["id"],)).fetchone()
                    existing = json.loads(row["state_json"]) if row and row["identity"] == identity else {}
                    state = merge_quota_observation(existing, observation)
                    if float(observation["observed_at"]) >= float(existing.get("observed_at") or 0):
                        state["source"] = observation.get("origin") or "passive"
                    if (observation.get("account_error") in ("account_on_hold", "invalid_grant")
                            and float(observation['observed_at']) >= float(existing.get('observed_at') or 0)
                            and float(observation['observed_at']) > float(existing.get('auth_verified_at') or 0)):
                        state["account_error"] = observation["account_error"]
                    observed = float(observation["observed_at"])
                    if observation.get("allowed"):
                        for key, window in state.get("windows", {}).items():
                            if (key not in observation.get("windows", {})
                                    and float(window.get("observed_at") or 0) < observed
                                    and (window.get("reset_at") is None or window["reset_at"] <= observed)):
                                window["exhausted"] = False
                                window["rejected"] = False
                                window["observed_at"] = observed
                                window.pop("upstream_status", None)
                    recovery = row["recovery_source"] if row and row["identity"] == identity else None
                    decision = quota_decision(state, observed)
                    if (observation.get("allowed") and observed >= float(existing.get('observed_at') or 0)
                            and not decision["blocked"] and not decision["retry_ready"]):
                        recovery = None
                    conn.execute("INSERT INTO account_quota_states(account_id,identity,state_json,"
                                 "recovery_source,updated_at) VALUES(?,?,?,?,?) ON CONFLICT(account_id) "
                                 "DO UPDATE SET identity=excluded.identity,state_json=excluded.state_json,"
                                 "recovery_source=excluded.recovery_source,updated_at=excluded.updated_at",
                                 (account["id"], identity, json.dumps(state), recovery, time.time()))
                    if not state.get("account_error") and any(
                            window.get("upstream_status") == "allowed_warning" and not window.get("rejected")
                            and existing.get("windows", {}).get(key, {}).get("rejected")
                            for key, window in state.get("windows", {}).items()):
                        self._recheck_quota_plans(conn, account, identity, existing)
                    return True
            finally:
                conn.close()

    def _recheck_quota_plans(self, conn: sqlite3.Connection, account: dict, identity: str, previous: dict) -> None:
        """提前原本因额度等待的计划，完整准入仍由原调度器核对。"""
        now = time.time()
        message = quota_decision(previous, now)["message"]
        if not message:
            limits = {"five_hour": account.get("warmup_quota_5h_limit_percent"),
                      "seven_day": account.get("warmup_quota_7d_limit_percent")}
            admission = conn.execute("SELECT * FROM warmup_quota_admissions WHERE account_id=? AND identity=?",
                                     (account["id"], identity)).fetchone()
            message = self._policy_decision(previous, limits, "warmup",
                                            admission=dict(admission) if admission else None)["message"]
        messages = (message, message + self._LEGACY_REJECTION_HINT, "等待被动额度更新或窗口重置")
        # 认领时仍检查计划状态和账号身份，原地排期保留现有的冷却及恢复许可。
        for table in ("projects_agents", "warmup_projects_agents"):
            conn.execute(f"UPDATE {table} SET schedule_next_at=? WHERE account_id=? AND schedule_identity=? "
                         "AND status='waiting' AND schedule_enabled=1 AND schedule_state='waiting' "
                         "AND schedule_next_at>? AND schedule_message IN (?,?,?)",
                         (now, account["id"], identity, now, *messages))

    def _quota_file_observation(self, row: dict, line: bytes) -> dict:
        """按已登记的来源取真实样本，游标仍可越过无关记录。"""
        empty = {"windows": {}, "observed_at": 0, "allowed": False}
        try:
            event = json.loads(line)
            if event.get("source") != row["source"] or event.get("identity") != row["identity"]:
                return empty
            observed = float(event["ts"])
            if not 0 < observed <= time.time() + 5:
                return empty
            if row["source"].startswith("cli:"):
                return statusline_quota_observation(event.get("rate_limits"), observed) if event.get("origin") == "cli" else empty
            observation = quota_observation(event.get("headers") or {}, int(event["status"]), observed)
            if event.get("origin") == "api":
                observation["origin"] = "api"
            if event.get("account_error") == "account_on_hold":
                observation["account_error"] = "account_on_hold"
            return observation
        except (ValueError, TypeError, KeyError, AttributeError):
            return empty

    def _repair_consumed_warnings(self, account: dict, row: dict, handle, file_identity: str,
                                  pending: dict) -> None:
        """在启动时核对仍生效的旧拒绝，修正原始响应明确允许的窗口。"""
        offset = row["byte_offset"]
        while pending and handle.tell() < offset:
            line = handle.readline()
            if not line or not line.endswith(b"\n") or handle.tell() > offset:
                break
            observation = self._quota_file_observation(row, line)
            corrections = {}
            for key, window in observation.get("windows", {}).items():
                previous = pending.get(key)
                if not previous or any(previous.get(field) != window.get(field)
                                       for field in ("observed_at", "reset_at", "utilization")):
                    continue
                if window.get("upstream_status") == "allowed_warning":
                    corrections[key] = window
                elif window.get("upstream_status") == "rejected":
                    pending.pop(key)
            if corrections:
                # 比较当前字节位置，纠错不会倒退游标或重写同次响应的其他窗口。
                correction = {"windows": corrections, "observed_at": observation["observed_at"],
                              "origin": observation.get("origin")}
                if not self._observe(account, row["identity"], correction,
                                     (row, file_identity, offset)):
                    break
                for key in corrections:
                    pending.pop(key)

    def consume(self, account: dict, *, recover_warnings: bool = False) -> None:
        """
        消费该账号登记的真实响应，半行留待下轮，旧身份样本忽略。

        :param account: 当前账号行
        :param recover_warnings: 启动时复查已消费的原始警告样本
        :return: None
        """
        if self.remote_api:
            self.remote_api.pull(account)
        with self._lock:
            identity = _quota_identity(account)
            if (account_runtime and account.get("cc2api_account_id") is not None
                    and (not cluster_service or cluster_service.owns_local({'account_id': account['id']}))):
                connection = get_db()
                try:
                    environment = connection.execute("SELECT * FROM account_environments WHERE account_id=?", (account["id"],)).fetchone()
                    if environment:
                        with _db_lock:
                            with connection:
                                if cluster_service:
                                    location = connection.execute('SELECT n.kind,b.phase FROM account_node_assignments b '
                                        'JOIN cluster_nodes n ON n.id=b.node_id WHERE b.account_id=?', (account['id'],)).fetchone()
                                    if location is None or tuple(location) != ('local', 'ready'):
                                        raise ValueError('本机API额度登记期间节点归属已变化')
                                register_api_quota_cursor(connection, account_runtime.data, account['id'], identity,
                                    environment['environment_id'], remote=False)
                finally:
                    connection.close()
            conn = get_db()
            try:
                rows = conn.execute("SELECT * FROM quota_observation_cursors WHERE account_id=? AND identity=?",
                                    (account["id"], identity)).fetchall()
                location = conn.execute('SELECT b.node_id,b.revision,b.phase,e.environment_id,e.generation '
                    'FROM account_node_assignments b JOIN account_environments e ON e.account_id=b.account_id '
                    'WHERE b.account_id=?', (account['id'],)).fetchone() if cluster_service or self.remote_api else None
            finally:
                conn.close()
            pending = {}
            if recover_warnings:
                now = time.time()
                pending = {key: window for key, window in self.snapshot(account).get("windows", {}).items()
                           if key in ("five_hour", "seven_day") and window.get("rejected")
                           and not window.get("upstream_status") and (window.get("reset_at") or 0) > now
                           and window.get("utilization") is not None}
                # 合并后的 API 镜像保留跨节点观察，先读取它可跳过单次执行日志。
                rows.sort(key=lambda row: not row["source"].startswith("api:"))
            for row in rows:
                row = dict(row)
                if row['source'].startswith('api:') and location is not None:
                    row['_location'] = tuple(location)
                path = Path(row["path"])
                if not path.exists():
                    continue
                with path.open("rb") as handle:
                    # 镜像可能原子换代，文件身份和起点必须来自同一个已打开句柄。
                    stat = os.fstat(handle.fileno())
                    file_identity = f"{stat.st_dev}:{stat.st_ino}"
                    offset = int(row["byte_offset"])
                    if (row["file_identity"] not in (None, file_identity) or offset > stat.st_size):
                        offset = 0
                    if pending and offset and row["file_identity"] == file_identity and not row["source"].startswith("cli:"):
                        self._repair_consumed_warnings(account, row, handle, file_identity, pending)
                    handle.seek(offset)
                    while True:
                        line = handle.readline()
                        if not line or not line.endswith(b"\n"):
                            break
                        offset = handle.tell()
                        observation = self._quota_file_observation(row, line)
                        if not self._observe(account, identity, observation, (row, file_identity, offset)):
                            break
                        row.update(file_identity=file_identity, byte_offset=offset)
                        snapshot = self.snapshot(account) if observation.get('account_error') else {}
                        if (observation.get("account_error") and observation['observed_at'] >= float(snapshot.get('observed_at') or 0)
                                and observation['observed_at'] > float(snapshot.get('auth_verified_at') or 0)):
                            self.record_auth_failure(account, observation["account_error"])
            self._publish(account)

    def record_worker_limit(self, account: dict, window: str) -> None:
        """
        合成的明确额度错误作为拒绝补证；无可信 reset 时保持等待。

        :param account: 当前账号
        :param window: 已识别通用窗口或 unknown
        :return: None
        """
        with self._lock:
            now = time.time()
            if window == "unknown" and self.snapshot(account)["exhausted"]:
                return
            key = window if window in ("five_hour", "seven_day") else "unknown"
            self._observe(account, _quota_identity(account), {
                "windows": {key: {"observed_at": now, "rejected": True, "exhausted": True}},
                "observed_at": now, "allowed": False,
            })
            self._publish(account)

    def record_control_state(self, account: dict, source: str, payload: dict) -> None:
        """
        合并只读控制文件的补证，观察文件故障时仍保留等待事实。

        :param account: 当前账号
        :param source: 预期执行来源
        :param payload: sidecar 原子写入的控制对象
        :return: None
        """
        if not isinstance(payload, dict) or payload.get("source") != source or payload.get("status") != "quota_wait":
            return
        warmup_wait = False
        if payload.get("warmup_wait") is True and source.startswith("run:"):
            conn = get_db()
            try:
                run = conn.execute("SELECT run_kind,account_id,quota_attempt FROM runs WHERE id=?",
                                   (source.split(":")[1],)).fetchone()
            finally:
                conn.close()
            try:
                # workspace 的状态文件可写；只有 Recorder 私有控制补证才可跳过整体耗尽分类。
                control = _read_quota_control(source.split(':')[1], source) or {}
                warmup_wait = bool(run and run["run_kind"] == "warmup" and run["account_id"] == account["id"]
                                   and source == _quota_source(source.split(":")[1], run["quota_attempt"])
                                   and control.get("source") == source and control.get("warmup_wait") is True
                                   and control.get("status") == "quota_wait")
                if warmup_wait:
                    payload = control
            except (OSError, ValueError, AttributeError):
                pass
        with self._lock:
            claimed_windows = {}
            try:
                state = payload.get("quota_state") or {}
                if state.get("account_error") in ("account_on_hold", "invalid_grant"):
                    self.record_auth_failure(account, state["account_error"])
                    return
                observed = float(state.get("observed_at") or 0)
                if isinstance(state.get("windows"), dict) and 0 < observed <= time.time() + 5:
                    self._observe(account, _quota_identity(account), {**state, "allowed": False})
                    claimed_windows = {key: window for key, window in state["windows"].items()
                                       if key in ("five_hour", "seven_day", "unknown") and isinstance(window, dict)
                                       and (window.get("exhausted") or window.get("rejected"))}
            except (ValueError, TypeError, AttributeError):
                pass
            snapshot = self.snapshot(account)
            # 已核对的同次预警不应从旧控制文件回退成未知耗尽。
            corrected_control = bool(claimed_windows) and all(
                snapshot["windows"].get(key, {}).get("upstream_status") == "allowed_warning"
                and snapshot["windows"][key].get("observed_at") == (window.get("observed_at") or observed)
                for key, window in claimed_windows.items())
            if (not snapshot["exhausted"] and not snapshot.get("account_error")
                    and not warmup_wait and not corrected_control):
                self.record_worker_limit(account, "unknown")
            self._publish(account)

    def record_auth_failure(self, account: dict, code: str) -> None:
        """
        固化不可自动恢复的账号错误并收口其它等待任务。

        :param account: 当前账号
        :param code: account_on_hold 或 invalid_grant
        :return: None
        """
        if code not in ("account_on_hold", "invalid_grant"):
            return
        with self._lock:
            identity = _quota_identity(account)
            with _db_lock:
                conn = get_db()
                try:
                    with conn:
                        row = conn.execute("SELECT state_json,identity FROM account_quota_states WHERE account_id=?", (account["id"],)).fetchone()
                        state = json.loads(row["state_json"]) if row and row["identity"] == identity else {}
                        state["account_error"] = code
                        conn.execute("INSERT INTO account_quota_states(account_id,identity,state_json,updated_at) VALUES(?,?,?,?) "
                                     "ON CONFLICT(account_id) DO UPDATE SET identity=excluded.identity,state_json=excluded.state_json,recovery_source=NULL,updated_at=excluded.updated_at",
                                     (account["id"], identity, json.dumps(state), time.time()))
                        conn.execute("UPDATE task_batches SET status='paused',next_launch_at=NULL WHERE account_id=? AND status IN ('active','quota_wait')", (account["id"],))
                        conn.execute("UPDATE task_batch_items SET status='auth_failed' WHERE run_id IN (SELECT id FROM runs WHERE account_id=? AND status='quota_wait')", (account["id"],))
                        conn.execute("UPDATE runs SET status='auth_failed',error=?,ended_at=? WHERE account_id=? AND status='quota_wait'", (code, time.time(), account["id"]))
                        conn.execute("UPDATE accounts SET warmup_enabled=0,warmup_next_run_at=NULL,warmup_last_status='paused',warmup_last_error=? "
                                     "WHERE id=? AND warmup_enabled=1", (code, account["id"]))
                finally:
                    conn.close()
            self._publish(account)

    def record_manual_usage(self, account: dict, usage: dict, source: str = "manual") -> dict:
        """
        合并用户手动 usage 查询的可信窗口。

        :param account: 查询对应账号
        :param usage: 已标准化的手动额度结果
        :param source: 观察来源；默认 manual，兼容历史导入来源
        :return: 本次有效窗口观察；失败结果返回空对象
        """
        if not usage.get("ok"):
            return {}
        headers = {}
        for key, name in (("five_hour", "5h"), ("seven_day", "7d"), ("seven_day_fable", "7d_oi")):
            window = usage.get(key)
            if isinstance(window, dict) and window.get("utilization") is not None:
                headers[f"anthropic-ratelimit-unified-{name}-utilization"] = str(float(window["utilization"]) / 100)
                headers[f"anthropic-ratelimit-unified-{name}-reset"] = window.get("resets_at")
        with self._lock:
            now = time.time()
            previous = self.snapshot(account) if source == "manual" else {}
            observation = quota_observation(headers, 200, now)
            for window in observation["windows"].values():
                window["usage_idle"] = False
            for key in ("five_hour", "seven_day", "seven_day_fable"):
                window = usage.get(key)
                if not isinstance(window, dict) or type(window.get("utilization")) not in (int, float) or window["utilization"] != 0:
                    continue
                reset = quota_timestamp(window.get("resets_at"))
                if window.get("resets_at") is None or (reset is not None and reset <= now):
                    # 不伪造未来重置时间，只记录本次人工查询确认的空闲窗口。
                    observation["windows"][key] = {"observed_at": now, "utilization": 0.0,
                        "reset_at": reset, "resets_at": window.get("resets_at"),
                        "rejected": False, "exhausted": False, "usage_idle": True}
            observation["origin"] = source
            self._observe(account, _quota_identity(account), observation)
            # 显式人工核实只影响未来新操作，已经收口的认证失败 run 不会自动重跑。
            if source == "manual" and all(key in observation["windows"] and not observation["windows"][key]["exhausted"] for key in ("five_hour", "seven_day")):
                with _db_lock:
                    conn = get_db()
                    try:
                        with conn:
                            row = conn.execute("SELECT state_json FROM account_quota_states WHERE account_id=?", (account["id"],)).fetchone()
                            state = json.loads(row["state_json"])
                            state.pop("account_error", None)
                            # 保存人工核验时序，镜像轮转或迁移重读不能重新固化已解除的旧错误。
                            state['auth_verified_at'] = now
                            conn.execute("UPDATE account_quota_states SET state_json=? WHERE account_id=?", (json.dumps(state), account["id"]))
                    finally:
                        conn.close()
            state = self._publish(account)
            if source == "manual" and observation["windows"] and not state.get("account_error"):
                with _db_lock:
                    conn = get_db()
                    try:
                        with conn:
                            self._recheck_quota_plans(conn, account, state["identity"], previous)
                    finally:
                        conn.close()
            return observation

    def start(self) -> None:
        """启动被动观察后台，不执行任何主动额度请求。

        :return: None
        """
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """停止被动观察后台。

        :return: None
        """
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def recover(self) -> None:
        """消费重启前观察并清理旧执行，恢复等待事实。

        :return: None
        """
        conn = get_db()
        try:
            accounts = [dict(row) for row in conn.execute("SELECT * FROM accounts WHERE deleted_at IS NULL")]
            runs = [dict(row) for row in conn.execute("SELECT * FROM runs WHERE deleted_at IS NULL "
                                                      "AND status IN ('quota_wait','queued','running','stopping')")]
            observed_runs = {row["source"].split(":")[1] for row in conn.execute("SELECT source FROM quota_observation_cursors WHERE source LIKE 'run:%'")}
        finally:
            conn.close()
        by_id = {account["id"]: account for account in accounts}
        for account in accounts:
            self.consume(account, recover_warnings=True)
            state = self.snapshot(account)
            if state.get("account_error"):
                self.record_auth_failure(account, state["account_error"])
        for run in runs:
            if PROJECTS_AGENT_ENABLED and run['run_kind'] in PROJECT_RUN_KINDS:
                # 旧 Projects 已进入只读历史；重启恢复不能重新认领或改写旧执行。
                continue
            if cluster_runner:
                try:
                    remote = cluster_runner.for_run(run['id'])
                except ValueError:
                    # 原账本损坏由节点恢复入口保留该账号占用，其他账号继续初始化。
                    continue
                if remote is not None and remote['record']['work']['task']['quota_attempt'] == run['quota_attempt']:
                    # 远程恢复由原操作后台核对真实停止；单节点离线不阻塞中央启动。
                    continue
            account = by_id.get(run["account_id"])
            if (run["status"] == "queued" and run.get("window_wait_until") is not None
                    and run.get("started_at") is None and not run.get("worker_container") and not run.get("stop_requested_at")):
                # 时间窗口排队还没产生执行，由专用恢复入口重投，不能当作崩溃任务清理。
                continue
            control_status = self._recover_control(account, run) if account else None
            state = self.snapshot(account) if account else {}
            threshold_guarded = False
            if account and run["run_kind"] == "warmup":
                threshold_guarded = bool(self.warmup_snapshot(account)["enabled"])
            elif account and run["run_kind"] in {"normal", *PROJECT_RUN_KINDS}:
                threshold_guarded = bool(self.policy_snapshot(account, "normal")["blocked"])
            if (run["status"] != "quota_wait" and not state.get("exhausted")
                    and not run["quota_attempt"] and run["id"] not in observed_runs and not control_status and not threshold_guarded):
                continue
            # 严格清理必须成功才启用自动恢复，覆盖容器已创建但 ID 尚未落库的崩溃点。
            self.runner.cleanup_quota_run(run["id"])
            if account and self._cancel_changed_identity(run, account):
                continue
            if account:
                self.consume(account)
                control_status = self._recover_control(account, run) or control_status
                state = self.snapshot(account)
            if control_status == "failed":
                # 原子控制文件损坏是执行失败，不能把未知门禁当成可恢复任务。
                with _db_lock:
                    conn = get_db()
                    try:
                        with conn:
                            conn.execute("UPDATE runs SET status=CASE WHEN stop_requested_at IS NOT NULL OR status='stopping' "
                                         "THEN 'stopped' ELSE 'failed' END,error='服务重启前额度门禁执行异常',ended_at=? "
                                         "WHERE id=? AND quota_attempt=? AND status IN ('queued','running','stopping','quota_wait')",
                                         (time.time(), run["id"], run["quota_attempt"]))
                    finally:
                        conn.close()
                if scheduler:
                    scheduler._update_batch_item_for_run(run["id"], scheduler._get_run_state(run["id"])["status"])
                continue
            if scheduler and run["status"] in ("queued", "running", "stopping"):
                if run["status"] == "stopping":
                    scheduler._update_attempt(run["id"], int(run["quota_attempt"]), status="stopped", ended_at=time.time())
                    scheduler._update_batch_item_for_run(run["id"], "stopped")
                elif account and (state.get("exhausted") or state.get("account_error") or run["quota_attempt"] or threshold_guarded):
                    scheduler._mark_quota_wait(run["id"], account, int(run["quota_attempt"]))
                else:
                    scheduler._update_attempt(run["id"], int(run["quota_attempt"]), status="failed", error="服务重启前执行已中断", ended_at=time.time())
                    scheduler._update_batch_item_for_run(run["id"], "failed")
                if warmup_scheduler:
                    warmup_scheduler.handle_run_terminal(run["id"], account.get("cc2api_account_id") if account else None)
        with _db_lock:
            conn = get_db()
            try:
                with conn:
                    conn.execute("UPDATE account_quota_states SET recovery_source=NULL")
            finally:
                conn.close()

    def _recover_control(self, account: dict, run: dict) -> Optional[str]:
        """恢复日志故障时留下的独立补证；身份和代次仍以原执行为准。"""
        if run.get("quota_identity") and run["quota_identity"] != _quota_identity(account):
            return None
        source = _quota_source(run["id"], int(run["quota_attempt"]))
        try:
            payload = _read_quota_control(run['id'], source)
            if payload is None:
                return None
            if not isinstance(payload, dict) or payload.get("source") != source:
                return "failed"
            if payload.get("status") == "quota_wait":
                self.record_control_state(account, source, payload)
                return "quota_wait"
        except (OSError, ValueError):
            pass
        return "failed"

    @background_activity
    def tick(self) -> None:
        """消费真实响应并恢复已有等待工作，不发送探测。

        :return: None
        """
        conn = get_db()
        try:
            accounts = [dict(row) for row in conn.execute("SELECT * FROM accounts WHERE deleted_at IS NULL")]
        finally:
            conn.close()
        for account in accounts:
            if self._stop.is_set():
                break
            try:
                self.consume(account)
                if continue_manager:
                    continue_manager.quota_tick(account)
                if not account["enabled"]:
                    continue
                self._resume_account(account)
            except Exception:
                # 文件或单账号容器异常不影响其它账号；下一轮仍保留门禁事实。
                continue

    def _loop(self) -> None:
        while not self._stop.is_set():
            if login_manager:
                login_manager.sweep_expired()
            self.tick()
            self._stop.wait(2)

    def _resume_account(self, account: dict) -> None:
        state = self.snapshot(account)
        if state["blocked"] or not scheduler or not _account_run_window(account)["allowed"]:
            return
        conn = get_db()
        try:
            rows = [dict(row) for row in conn.execute(
                "SELECT r.*,t.prompt,t.timeout_sec FROM runs r JOIN tasks t ON r.task_id=t.id "
                "WHERE r.account_id=? AND r.status='quota_wait' AND r.deleted_at IS NULL AND t.deleted_at IS NULL "
                "AND r.stop_requested_at IS NULL ORDER BY r.created_at,r.id", (account["id"],))]
        finally:
            conn.close()
        for run in rows:
            if PROJECTS_AGENT_ENABLED and run['run_kind'] in PROJECT_RUN_KINDS:
                continue
            if run["run_kind"] in PROJECT_RUN_KINDS and (not project_iterations or not project_iterations.execution_allowed(run["id"])):
                continue
            if self._cancel_changed_identity(run, account):
                continue
            if scheduler.is_executing(run["id"], int(run["quota_attempt"])):
                continue
            if cluster_runner:
                try:
                    remote = cluster_runner.for_run(run['id'])
                except ValueError:
                    continue
                if remote is not None and remote['phase'] != 'closed':
                    # 原节点未确认停止时保留旧attempt，恢复不能越过未知执行另建来源。
                    continue
            if run['run_kind'] in PROJECT_RUN_KINDS and project_iterations.scenarios.finish_captured_quota(run['id']):
                continue
            if run["run_kind"] == "capture" and run["quota_resume_at"] is not None and run["quota_resume_at"] > time.time():
                continue
            if run["run_kind"] == "capture":
                if not self.capture_resume_ready(run["id"]):
                    continue
            if run["run_kind"] == "warmup" and not account.get("warmup_enabled"):
                continue
            attempt = int(run["quota_attempt"]) + 1
            source = _quota_source(run["id"], attempt)
            with _oauth_owner_lock(str(account["name"])):
                conn = get_db()
                try:
                    current = _get_available_account(conn, int(account["id"]))
                    parent = conn.execute("SELECT status,deleted_at FROM task_batches WHERE id=?", (run["batch_id"],)).fetchone() if run["batch_id"] else None
                finally:
                    conn.close()
                if not current or (parent and (parent["deleted_at"] or parent["status"] not in ("active", "quota_wait"))):
                    continue
                account = dict(current)
                if not _account_run_window(account)["allowed"]:
                    continue
                workload = (
                    _execution_workload(run["run_kind"])
                )
                if workload == "warmup" and (
                        not account.get("warmup_enabled") or self.policy_snapshot(account, workload, source)["blocked"]):
                    continue
                if workload == "normal" and self.policy_snapshot(account, workload, source)["blocked"]:
                    continue
                self.runner.cleanup_quota_run(run["id"])
                if not self.admit(account, source, workload=workload):
                    continue
                with _db_lock:
                    conn = get_db()
                    try:
                        with conn:
                            # 新代次还未发起执行，不能让上一代的开始时间阻止窗口排队的重启恢复。
                            cur = conn.execute("UPDATE runs SET status='queued',quota_attempt=?,quota_resume_at=NULL,error=NULL,started_at=NULL,"
                                               "worker_container=NULL,sidecar_container=NULL,ended_at=NULL WHERE id=? AND status='quota_wait' "
                                               "AND quota_attempt=? AND stop_requested_at IS NULL AND deleted_at IS NULL",
                                               (attempt, run["id"], run["quota_attempt"]))
                            if cur.rowcount:
                                conn.execute("UPDATE task_batch_items SET status='queued',updated_at=julianday('now') WHERE run_id=? AND status='quota_wait'", (run["id"],))
                    finally:
                        conn.close()
                if not cur.rowcount:
                    self.release(account, source)
                    continue
            task = {"id": run["task_id"], "prompt": run["prompt"], "timeout_sec": run["timeout_sec"],
                    "claude_code_version": run["claude_code_version"], "claude_effort_level": run["claude_effort_level"],
                    "quota_attempt": attempt, "model_override": run["execution_model"],
                    "followup_plan_json": run.get("followup_plan_json"),
                    "followup_timing_json": run.get("followup_timing_json"),
                    "capture_full_http": run["run_kind"] == "capture", "capture_mode": run["capture_mode"],
                    "capture_permission_mode": run["capture_permission_mode"]}
            scheduler.submit(run["id"], account, task)
        state = self.snapshot(account)
        if state["blocked"] or state["recovery_source"]:
            return
        normal_policy = self.policy_snapshot(account, "normal", quota_state=state)
        warmup_state = self.warmup_snapshot(account)
        with _db_lock:
            conn = get_db()
            try:
                with conn:
                    batches = [] if normal_policy["blocked"] else conn.execute(
                        "SELECT id FROM task_batches b WHERE account_id=? AND status='quota_wait' AND deleted_at IS NULL "
                        "AND NOT EXISTS(SELECT 1 FROM runs r WHERE r.batch_id=b.id AND r.status IN ('quota_wait','queued','running','stopping'))",
                        (account["id"],),
                    ).fetchall()
                    if state["retry_ready"]:
                        batches = batches[:1]
                    for batch in batches:
                        conn.execute("UPDATE task_batches SET status='active'" +
                                     ("" if account_runtime else ",next_launch_at=NULL") +
                                     " WHERE id=? AND status='quota_wait'", (batch["id"],))
                    conn.execute("UPDATE accounts SET warmup_next_run_at=?,warmup_last_status='scheduled',warmup_last_error=NULL "
                                 "WHERE id=? AND warmup_enabled=1 AND warmup_last_status='quota_wait' "
                                 "AND ?=0 "
                                 "AND NOT EXISTS(SELECT 1 FROM runs WHERE account_id=? AND run_kind='warmup' AND status IN ('quota_wait','queued','running','stopping'))",
                                 (time.time(), account["id"], int(warmup_state["blocked"]), account["id"]))
            finally:
                conn.close()
        for batch in batches:
            scheduler.submit_batch(batch["id"])

    def capture_resume_ready(self, run_id: str) -> bool:
        """
        抓包 run 与抓包续聊共同遵守自动恢复的串行和启动间隔。

        :param run_id: 待恢复的原 run ID
        :return: 无其它抓包执行且距最近启动至少 120 秒时返回 True
        """
        conn = get_db()
        try:
            active = conn.execute("SELECT 1 FROM runs WHERE run_kind='capture' AND id!=? "
                                  "AND status IN ('queued','running','stopping') LIMIT 1", (run_id,)).fetchone()
            recent = conn.execute("SELECT MAX(started_at) FROM runs WHERE run_kind='capture'").fetchone()[0] or 0
        finally:
            conn.close()
        if continue_manager:
            with continue_manager._lock:
                if any(session.run.get("run_kind") == "capture" and session.status == "running"
                       for session in continue_manager.sessions.values()):
                    return False
                recent = max(recent, continue_manager._capture_started_at)
        return not active and recent + 120 <= time.time()

    def _cancel_changed_identity(self, run: dict, account: dict) -> bool:
        previous = run.get("quota_identity")
        if not previous or previous == _quota_identity(account):
            return False
        with _db_lock:
            conn = get_db()
            try:
                with conn:
                    cur = conn.execute("UPDATE runs SET status='auth_failed',error='账号身份已变化，请人工重新运行',ended_at=? "
                                       "WHERE id=? AND quota_attempt=? AND status IN ('queued','running','quota_wait') AND stop_requested_at IS NULL",
                                       (time.time(), run["id"], run["quota_attempt"]))
                    if cur.rowcount:
                        conn.execute("UPDATE task_batch_items SET status='auth_failed' WHERE run_id=? AND status!='paused'", (run["id"],))
                        conn.execute("UPDATE task_batches SET status='paused',next_launch_at=NULL WHERE id=? AND status IN ('active','quota_wait')", (run["batch_id"],))
            finally:
                conn.close()
        return True


# ============== Docker 运行器 ==============
def _execution_workload(run_kind: Optional[str]) -> Optional[Literal["normal", "warmup"]]:
    """将项目迭代接入普通任务策略，不改变旧模式的含义。

    :param run_kind: 已持久化的运行类型。
    :return: 普通／养号策略，抓包等原独立类型返回 None。
    """
    return "warmup" if run_kind == "warmup" else "normal" if run_kind in {"normal", *PROJECT_RUN_KINDS} else None


def _public_quota(account: dict) -> dict:
    """读取页面可用的被动额度，参数为账号，返回不含身份或凭据哈希的摘要。"""
    snapshot = quota_guard.snapshot(account) if quota_guard else {}
    return {key: snapshot.get(key) for key in ("source", "known", "windows", "observed_at", "blocked", "exhausted", "resume_at", "retry_ready", "message", "account_error")}


def _public_quota_policy(account: dict, workload: Literal["normal", "warmup"] = "normal") -> dict:
    """返回页面需要的阈值和被动等待摘要，省略内部身份与许可。

    :param account: 当前账号
    :param workload: 普通任务或养号
    :return: 脱敏策略摘要
    """
    policy = quota_guard.policy_snapshot(account, workload) if quota_guard else {}
    return {key: policy.get(key) for key in (
        "enabled", "limits", "hit", "unknown", "blocked", "resume_at", "message", "refresh_retry_at")}


def _quota_source(run_id: str, attempt: int) -> str:
    """生成 run 的独立执行来源，参数为 run ID/代次，返回来源字符串。"""
    return f"run:{run_id}:{attempt}"


def _quota_control(run_id: str, source: str) -> Path:
    """生成不会被旧执行覆盖的控制目录，返回本地路径。"""
    # 独立于可写 workspace，避免生成项目清理目录或 worker chown 破坏只读控制契约。
    return BENCH_DATA / "quota-controls" / run_id / hashlib.sha256(source.encode()).hexdigest()[:20]


def _read_quota_control(run_id: str, source: str) -> dict | None:
    """只读原本机或节点root额度补证，保持原source与attempt归属。

    :param run_id: 原Run。
    :param source: 原执行来源。
    :return: 原补证；该次未产生控制文件时为None。
    """
    if cluster_continues:
        original = cluster_continues.for_source(run_id, source)
        if original is not None:
            return cluster_continues.quota_control(original)
    if cluster_runner:
        row = cluster_runner.for_run(run_id)
        if row is not None:
            if row['source'] != source:
                return None
            raw = cluster_runner.artifact(run_id, 'quota-control.json')
            return json.loads(raw) if raw is not None else None
    path = _quota_control(run_id, source) / 'pause.json'
    return json.loads(path.read_text()) if path.exists() else None


class Runner:
    """封装 sidecar + worker 的生命周期"""

    def __init__(self) -> None:
        self.client = docker.from_env()

    def _quota_mounts(self, account: dict, run_id: str, source: str, flows: Path, warmup: bool = False) -> tuple[dict, dict, dict]:
        if not quota_guard:
            return {}, {}, {}
        review = bool(account_runtime and account_runtime.reviews.is_review(run_id))
        if review:
            private = account_runtime.reviews.root_for_run(run_id)
            flows = private / 'flows'
            control = private / 'controls' / hashlib.sha256(source.encode()).hexdigest()[:20]
        elif account_runtime:
            flows = account_runtime.execution_flows(account, source, flows)
        if not review:
            control = _quota_control(run_id, source)
        env = quota_guard.prepare(account, source, flows, control, warmup=warmup)
        host_control = HOST_BENCH_DATA / control.relative_to(BENCH_DATA)
        return env, {
            str(HOST_BENCH_DATA / "quota" / str(account["id"])): {"bind": "/quota-account", "mode": "ro"},
            str(host_control): {"bind": "/quota-control", "mode": "rw"},
            str(HOST_BENCH_DATA / "workspaces" / run_id / ".claude-home"): {"bind": "/quota-credentials", "mode": "ro"},
        }, {str(host_control): {"bind": "/quota-control", "mode": "ro"}}

    def cleanup_quota_run(self, run_id: str) -> None:
        """
        严格清理原 run 容器，失败时阻止恢复，避免旧执行继续请求。

        :param run_id: 原 run ID
        :return: None
        """
        if cluster_runner and cluster_runner.for_run(run_id) is not None:
            cluster_runner.cleanup_run(run_id)
            return
        if account_runtime:
            with account_runtime.lock:
                jobs = [job for job in account_runtime.jobs.values() if job.get("run_id") == run_id]
            for job in jobs:
                account_runtime.cleanup(job["token"])
            return
        for name in (f"bench-worker-{run_id}", f"bench-sidecar-{run_id}"):
            try:
                container = self.client.containers.get(name)
            except NotFound:
                continue
            container.remove(force=True)

    def start_run(self, run_id: str, account: dict, task: dict) -> tuple[str, str]:
        """
        启动一次 run 的 sidecar 和 worker。

        :param run_id: runs.id
        :param account: accounts 表行
        :param task: 调度 payload，包含 run 创建时的版本、思考预算和权限模式快照
        :return: `(sidecar_id, worker_id)`
        """
        sidecar_name = f"bench-sidecar-{run_id}"
        worker_name = f"bench-worker-{run_id}"
        acc_name = account["name"]
        # 账号派生指纹:同账号每次 run 拿到一致的 hostname/MAC/LANG/machine-id,
        # TZ 允许显式覆盖；未配置时仍按账号名派生,跨账号保持差异化。
        fp = derive_fingerprint(acc_name)
        tz = _effective_account_timezone(account)

        capture_full_http = bool(task.get("capture_full_http"))
        managed_oauth = account.get("cc2api_account_id") is not None
        claude_code_version = _resolve_run_claude_code_version(
            task.get("claude_code_version")
        )
        claude_effort_level = _resolve_run_claude_effort_level(
            task.get("claude_effort_level")
        )
        permission_mode = _resolve_capture_permission_mode(
            task.get("capture_permission_mode")
        )
        timing = decode_followup_timing(task.get("followup_timing_json"),
            len(decode_followups(task.get("followup_plan_json"))))
        worker_env = cli_telemetry_environment({
            "TASK_PROMPT": task["prompt"],
            "TASK_FOLLOWUP_TIMING_JSON": json.dumps(timing, separators=(",", ":")) if timing else "",
            "TASK_FOLLOWUPS_JSON": encode_followups(decode_followups(task.get("followup_plan_json"))),
            "RUN_ID": run_id,
            "TIMEOUT_SEC": str(task.get("timeout_sec", 1800)),
            "ACC_NAME": acc_name,
            "CLAUDE_CODE_VERSION": claude_code_version,
            "CLAUDE_CODE_EFFORT_LEVEL": claude_effort_level,
            "CLAUDE_PERMISSION_MODE": permission_mode,
            "PROFILE_CLAUDE_CODE_EFFORT_LEVEL": CLAUDE_CODE_EFFORT_LEVEL,
            "CLEAN_WORKSPACE_DEPS": CLEAN_WORKSPACE_DEPS,
            "TIMEOUT_WRAPUP_SEC": str(timing["wrapup_sec"] if timing else TIMEOUT_WRAPUP_SEC),
            "OAUTH_CREDENTIAL_SYNC_INTERVAL_SEC": str(OAUTH_CREDENTIAL_SYNC_INTERVAL_SEC),
            "OAUTH_401_PROFILE_WAIT_SEC": str(OAUTH_401_PROFILE_WAIT_SEC),
            "CLAUDE_API_STALL_WATCHDOG_SEC": str(CLAUDE_API_STALL_WATCHDOG_SEC),
            "CLAUDE_API_STALL_MAX_RECOVERIES": str(CLAUDE_API_STALL_MAX_RECOVERIES),
            "CLAUDE_BUSY_INTERRUPT_GRACE_SEC": str(CLAUDE_BUSY_INTERRUPT_GRACE_SEC),
            "CLAUDE_API_STALL_RECOVERY_PROMPT": CLAUDE_API_STALL_RECOVERY_PROMPT,
            "OAUTH_REFRESH_BUFFER_SEC": str(OAUTH_REFRESH_BUFFER_SEC),
            "TZ": tz,
            "LANG": fp["lang"],
            "LC_ALL": fp["lang"],
        })
        source = _quota_source(run_id, int(task.get("quota_attempt") or 0))
        worker_env.update(QUOTA_SOURCE=source, QUOTA_WARMUP="1" if task.get("warmup") else "0")
        if task.get("resume_session_id"):
            worker_env["RESUME_SESSION_ID"] = task["resume_session_id"]
        if managed_oauth:
            worker_env["CC2API_MANAGED_OAUTH"] = "1"
        model_override = task.get("model_override")
        if isinstance(model_override, str) and model_override:
            # 只给当前 worker 进程传一次性模型覆盖，避免污染账号 profile settings。
            worker_env["CLAUDE_MODEL_OVERRIDE"] = model_override
        elif not capture_full_http and "model_override" not in task:
            # 普通 / 批量 run 复用抓包的 --model 一次性覆盖链路；
            # 抓包 run 留空时必须沿用自身默认模型，不能被页面或环境全局配置带偏。
            worker_env["CLAUDE_MODEL_OVERRIDE"] = effective_runtime_model()

        if cluster_runner and cluster_runner.routes(account):
            try:
                return cluster_runner.start(run_id, account, task, worker_env)
            except ValidationError:
                raise RuntimeBusy('所属节点执行配置需要核对，请查看节点和原任务状态') from None

        # 容器内创建运行目录（docker 会按宿主路径挂载到子容器）
        if not (project_iterations and project_iterations.run_context(run_id)):
            (BENCH_DATA / "workspaces" / run_id).mkdir(parents=True, exist_ok=True)
        if not account_runtime:
            (BENCH_DATA / "workspaces" / run_id / ".claude-home").mkdir(parents=True, exist_ok=True)
        review = bool(account_runtime and account_runtime.reviews.is_review(run_id))
        if not review:
            (BENCH_DATA / "flows" / acc_name / str(task["id"]) / run_id).mkdir(parents=True, exist_ok=True)
        CA_DIR.mkdir(parents=True, exist_ok=True)
        if not review:
            _persist_default_claude_settings(BENCH_DATA / "profiles" / acc_name)
            _persist_default_claude_top_config(BENCH_DATA / "profiles" / acc_name)
            _make_worker_owned(BENCH_DATA / "workspaces" / run_id)

        host_workspace = HOST_BENCH_DATA / "workspaces" / run_id
        host_claude_home = HOST_BENCH_DATA / "workspaces" / run_id / ".claude-home"
        host_flows = HOST_BENCH_DATA / "flows" / acc_name / str(task["id"]) / run_id
        host_profile = HOST_BENCH_DATA / "profiles" / acc_name
        host_ca = HOST_BENCH_DATA / "ca"
        sidecar_env = _sidecar_proxy_env(account)
        sidecar_env.update({
            "DNS_READY_HOST": DNS_READY_HOST,
            # 抓包 run 是诊断模式，必须独立于全局默认值保存完整 flow。
            "SAVE_FULL_FLOWS": "1" if capture_full_http else SAVE_FULL_FLOWS,
        })
        if capture_full_http:
            sidecar_env.update({
                "CAPTURE_FULL_HTTP": "1",
                "CAPTURE_MODE": str(task.get("capture_mode") or "full_http"),
                "CAPTURE_SCOPE": "all",
                "CAPTURE_TARGETS": "anthropic.com,claude.com",
                "CAPTURE_MAX_BODY_BYTES": "0",
            })
        quota_env, quota_sidecar_volumes, quota_worker_volumes = self._quota_mounts(
            account, run_id, source, FLOWS_DIR / acc_name / str(task["id"]) / run_id, warmup=bool(task.get("warmup")))
        sidecar_env.update(quota_env)
        if capture_full_http:
            sidecar_env['CAPTURE_CONTEXT'] = capture_context_json(source, claude_code_version,
                run_id=run_id, version_source=task.get('claude_code_version_source'))
        worker_env.update({key: value for key, value in quota_env.items() if key in ("QUOTA_SOURCE", "QUOTA_SIGNAL_FILE", "QUOTA_WARMUP")})
        if managed_oauth:
            worker_env["CC2API_MANAGED_OAUTH"] = "1"
            for marker_name in (
                ".cc2api-oauth-refresh-request.json",
                ".cc2api-oauth-refresh-result.json",
            ):
                try:
                    (WORKSPACES_DIR / run_id / marker_name).unlink()
                except FileNotFoundError:
                    pass

        if account_runtime:
            return account_runtime.start_run(account, task, run_id, worker_env, sidecar_env)
        sidecar_id: Optional[str] = None
        worker_id: Optional[str] = None
        try:
            # --- sidecar：透明代理 + MITM ---
            # hostname + mac_address 由账号派生,worker 共享其 netns 后出口 MAC 即此值
            sidecar = self.client.containers.run(
                SIDECAR_IMAGE,
                name=sidecar_name,
                hostname=fp["hostname"],
                mac_address=fp["mac"],
                detach=True,
                auto_remove=False,
                cap_add=["NET_ADMIN"],
                devices=["/dev/net/tun:/dev/net/tun"],
                volumes={
                    str(host_flows): {"bind": "/flows", "mode": "rw"},
                    str(host_ca): {"bind": "/ca", "mode": "rw"},
                    **quota_sidecar_volumes,
                },
                environment=sidecar_env,
            )
            sidecar_id = sidecar.id

            _wait_sidecar_ready(self.client, sidecar_id)

            # --- worker：共享 sidecar 网络命名空间 ---
            # 注意:network_mode=container:xxx 时 Docker 拒绝同时传 hostname,
            # worker 会自动继承 sidecar 的 hostname —— 这正好是我们想要的语义,
            # 所以不显式传 hostname,让 sidecar 的 fp["hostname"] 自然生效。
            # ACC_NAME 注入用于 entrypoint 写 /etc/machine-id;TZ/LANG/LC_ALL 影响
            # Claude Code 在 system prompt 与 telemetry 里上报的字面值
            worker = self.client.containers.run(
                WORKER_IMAGE,
                name=worker_name,
                # mem_limit + memswap_limit 同值:走 cgroup,Node 的
                # constrainedMemory 自动反映此值;同值禁止 swap,Node 撞上限直接
                # 被 oom-killer 杀(明确失败 > 走 swap 死撑)
                mem_limit=fp["mem"],
                memswap_limit=fp["mem"],
                detach=True,
                auto_remove=False,
                network_mode=f"container:{sidecar_name}",
                volumes={
                    str(host_profile): {"bind": "/mnt/profile", "mode": "rw"},
                    str(host_workspace): {"bind": "/workspace", "mode": "rw"},
                    str(host_claude_home): {"bind": f"{WORKER_HOME}/.claude", "mode": "rw"},
                    str(host_ca): {"bind": "/etc/mitm", "mode": "ro"},
                    **quota_worker_volumes,
                },
                environment=worker_env,
            )
            worker_id = worker.id
            return sidecar_id, worker_id
        except Exception:
            # worker 创建失败时 sidecar 已经可能存在；外层拿不到 id，所以这里收口。
            self.cleanup(sidecar_id, worker_id)
            raise

    def persist_worker_profile(
        self,
        worker_id: Optional[str],
        profile_effort_level: str = CLAUDE_CODE_EFFORT_LEVEL,
    ) -> None:
        """
        在停止容器前尽量把运行时本地配置回写 profile。

        :param worker_id: worker 容器 ID
        :param profile_effort_level: 回写账号 profile 时保留的思考预算兜底值
        :return: None
        """
        if account_runtime or not worker_id:
            return
        try:
            api = self.client.api
            cmd = (
                "mkdir -p \"$HOME/.claude\"; "
                "cp \"$HOME/.claude.json\" \"$HOME/.claude/.claude.json\" 2>/dev/null || true; "
                "if [ -d /mnt/profile ] && [ -w /mnt/profile ]; then "
                "if [ -f \"$HOME/.claude/settings.json\" ]; then "
                "node - \"$HOME/.claude/settings.json\" \"$PROFILE_CLAUDE_CODE_EFFORT_LEVEL\" "
                "> /tmp/profile-settings.json <<'JS' || cp \"$HOME/.claude/settings.json\" /tmp/profile-settings.json\n"
                "const fs = require('fs');\n"
                "const path = process.argv[2];\n"
                "const effort = process.argv[3] || 'max';\n"
                "const data = JSON.parse(fs.readFileSync(path, 'utf8'));\n"
                "const settings = data && typeof data === 'object' ? data : {};\n"
                "const env = settings.env && typeof settings.env === 'object' ? settings.env : {};\n"
                "settings.env = {...env, CLAUDE_CODE_EFFORT_LEVEL: effort};\n"
                "process.stdout.write(`${JSON.stringify(settings, null, 2)}\\n`);\n"
                "JS\n"
                "cp /tmp/profile-settings.json /mnt/profile/settings.json 2>/dev/null || true; "
                "fi; "
                "cp \"$HOME/.claude/.claude.json\" /mnt/profile/.claude.json 2>/dev/null || true; "
                "chown node:node /mnt/profile/settings.json /mnt/profile/.claude.json 2>/dev/null || true; "
                "fi"
            )
            ex = api.exec_create(
                worker_id,
                ["sh", "-lc", cmd],
                stdout=True,
                stderr=True,
                environment={
                    "HOME": WORKER_HOME,
                    "PROFILE_CLAUDE_CODE_EFFORT_LEVEL": profile_effort_level,
                },
                workdir=WORKER_HOME,
            )
            api.exec_start(ex["Id"])
        except Exception:
            # 容器可能已经退出或被删除；停止路径不应被配置兜底阻断。
            pass

    def wait_worker(self, worker_id: str) -> int:
        """等待当前执行完成；自设额度阈值只约束下一轮启动。

        :param worker_id: 本代完整执行标识。
        :return: 实际进程退出码。
        """
        if cluster_runner and cluster_runner.handles(worker_id):
            return cluster_runner.wait_worker(worker_id)
        if account_runtime:
            return account_runtime.wait_worker(worker_id)
        worker = self.client.containers.get(worker_id)
        result = worker.wait()
        return int(result.get("StatusCode", -1))

    def read_worker_status(self, run_id: str) -> dict:
        """
        读取 worker 写入的轻量状态文件，用于区分普通失败和认证失败。

        :param run_id: runs.id
        :return: 状态字典；文件缺失或格式异常时返回空 dict
        """
        if cluster_runner and cluster_runner.for_run(run_id) is not None:
            return cluster_runner.status(run_id)
        path = account_runtime.run_artifact_path(run_id, "status.json") if account_runtime else (
            WORKSPACES_DIR / run_id / ".bench-status.json"
        )
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def cleanup(self, sidecar_id: Optional[str], worker_id: Optional[str]) -> None:
        if cluster_continues and cluster_continues.handles(worker_id or sidecar_id):
            cluster_continues.cleanup(worker_id or sidecar_id)
            return
        if cluster_runner and cluster_runner.handles(worker_id or sidecar_id):
            cluster_runner.cleanup(worker_id or sidecar_id)
            return
        if account_runtime:
            if worker_id or sidecar_id:
                account_runtime.cleanup(worker_id or sidecar_id)
            return
        for cid in (worker_id, sidecar_id):
            if not cid:
                continue
            try:
                c = self.client.containers.get(cid)
                try:
                    c.stop(timeout=5)
                except Exception:
                    pass
                c.remove(force=True)
            except Exception:
                # 容器可能已经被 remove
                pass

    def watch_managed_oauth_refresh(
        self,
        run_id: str,
        account: dict,
        stop_event: threading.Event,
        worker_id: Optional[str] = None,
    ) -> None:
        """
        监听 managed worker 的单次 401 刷新请求并交给 cc2api 处理。

        :param run_id: 当前 runs.id
        :param account: 已绑定 cc2api 的 bench accounts 行
        :param stop_event: worker 收口后用于停止 watcher 的事件
        :param worker_id: v3 当前执行 token，阻止旧刷新回调覆盖新执行
        :return: None
        """
        if cluster_runner and cluster_runner.handles(worker_id):
            cluster_runner.watch_managed_oauth_refresh(worker_id, account, stop_event,
                lambda: _sync_bound_account_credentials_locked(account, 600, force_refresh=True),
                _oauth_owner_lock(account['name']))
            return
        if account_runtime:
            request_path = account_runtime.run_artifact_path(run_id, "oauth-refresh-request.json")
            result_path = account_runtime.run_artifact_path(run_id, "oauth-refresh-result.json")
        else:
            workspace = WORKSPACES_DIR / run_id
            request_path = workspace / ".cc2api-oauth-refresh-request.json"
            result_path = workspace / ".cc2api-oauth-refresh-result.json"
        while not stop_event.wait(1):
            if not request_path.exists():
                continue
            try:
                if account_runtime and account.get('cc2api_account_id') is None:
                    job = account_runtime.job_for_container(worker_id or 'expired')
                    if job.get('execution_role') != 'project-review':
                        return
                    # 本地刷新需要排他owner；必须先严格释放评审shared holder，避免自锁。
                    account_runtime.reviews.defer_owner_refresh(job)
                    account_runtime.reviews.wait_owner_refresh_exit(job)
                    account_runtime.cleanup(worker_id)
                    account_runtime.reviews.retry_owner_refresh(account,_refresh_project_review_owner)
                    return
                _sync_bound_account_credentials(account, 600, force_refresh=True)
                if stop_event.is_set():
                    return
                if account_runtime:
                    job = account_runtime.job_for_container(worker_id or "expired")
                    with account_runtime.environment_lock(job["row"]["environment_id"]):
                        account_runtime.job_for_container(worker_id or "expired")
                        if job.get('execution_role') == 'project-review':
                            account_runtime.reviews.sync_credentials(job)
                        _write_json_atomically(result_path, {"ok": True})
                    return
                _write_json_atomically(result_path, {"ok": True})
            except Exception as exc:
                if stop_event.is_set():
                    return
                if account_runtime:
                    try:
                        job = account_runtime.job_for_container(worker_id or "expired")
                    except ValueError:
                        return
                    with account_runtime.environment_lock(job["row"]["environment_id"]):
                        try:
                            account_runtime.job_for_container(worker_id or "expired")
                        except ValueError:
                            return
                        _write_json_atomically(result_path, {"ok": False, "error": _redact_cc2api_error(exc)})
                    return
                _write_json_atomically(
                    result_path,
                    {"ok": False, "error": _redact_cc2api_error(exc)},
                )
            return

    def sync_managed_credentials_to_worker(self, worker_id: str) -> None:
        """
        把 profile 最新 AT 同步到 continue worker，并从运行副本移除 RT。

        :param worker_id: continue worker 容器 ID
        :return: None
        """
        if cluster_continues and cluster_continues.handles(worker_id):
            cluster_continues.sync_credentials(worker_id)
            return
        if account_runtime:
            job = account_runtime.job_for_container(worker_id)
            account_runtime.sync_credentials(job["row"], job["account"])
            if job.get('execution_role') == 'project-review':
                account_runtime.reviews.sync_credentials(job)
            return
        script = """
const fs = require('fs');
const src = '/mnt/profile/.credentials.json';
const dst = `${process.env.HOME}/.claude/.credentials.json`;
const data = JSON.parse(fs.readFileSync(src, 'utf8'));
const oauth = data && data.claudeAiOauth;
if (!oauth || typeof oauth.accessToken !== 'string' || !oauth.accessToken) {
  throw new Error('managed OAuth credentials invalid');
}
delete oauth.refreshToken;
const tmp = `${dst}.tmp.${process.pid}`;
fs.writeFileSync(tmp, `${JSON.stringify(data, null, 2)}\n`, 'utf8');
fs.renameSync(tmp, dst);
"""
        api = self.client.api
        ex = api.exec_create(
            worker_id,
            ["node", "-e", script],
            stdout=True,
            stderr=True,
            user=WORKER_USER,
            environment={"HOME": WORKER_HOME},
            workdir=WORKER_HOME,
        )
        api.exec_start(ex["Id"])
        inspected = api.exec_inspect(ex["Id"])
        if inspected.get("ExitCode") not in (0, None):
            raise ValueError("同步 managed OAuth 凭据到继续对话 worker 失败")

    def start_continue(self, sid: str, run: dict, account: dict, session_id: str) -> tuple[str, str]:
        """
        启动一个继续对话容器。

        :param sid: continue session id
        :param run: runs 表行
        :param account: accounts 表行
        :param session_id: Claude session id
        :return: (sidecar_id, worker_id)
        """
        if cluster_continues and cluster_continues.routes(account):
            current = continue_manager.get(sid) if continue_manager else None
            work = ContinueWork(id=run['id'], account_id=account['id'], task=ContinueTask(id=run['task_id']), sid=sid,
                generation=current.generation if current else int(run.get('continue_generation') or 0), session_id=session_id,
                version=_resolve_run_claude_code_version(run.get('claude_code_version')),
                version_source=run.get('claude_code_version_source'),
                permission_mode=_resolve_capture_permission_mode(run.get('capture_permission_mode')),
                model=run.get('execution_model') or run.get('capture_model_override') or '',
                capture_full_http=bool(run.get('capture_full_http') or run.get('run_kind') == 'capture'))
            return cluster_continues.start(work, account)
        if account_runtime:
            flows = FLOWS_DIR / account["name"] / str(run["task_id"]) / run["id"] / f"continue-{sid}"
            current = continue_manager.get(sid) if continue_manager else None
            source = f"continue:{sid}:{current.generation if current else 0}"
            quota_env, _, _ = self._quota_mounts(account, run["id"], source, flows)
            return account_runtime.begin_continue(account, run, sid, quota_env, flows)
        sidecar_name = f"bench-continue-sidecar-{sid}"
        worker_name = f"bench-continue-worker-{sid}"
        acc_name = account["name"]
        fp = derive_fingerprint(acc_name)
        tz = _effective_account_timezone(account)
        CA_DIR.mkdir(parents=True, exist_ok=True)
        workspace_dir = WORKSPACES_DIR / run["id"]
        claude_home_dir = workspace_dir / ".claude-home"
        profile_dir = PROFILES_DIR / acc_name
        managed_oauth = account.get("cc2api_account_id") is not None
        if managed_oauth:
            for marker_name in (
                ".cc2api-oauth-refresh-request.json",
                ".cc2api-oauth-refresh-result.json",
            ):
                try:
                    (workspace_dir / marker_name).unlink()
                except FileNotFoundError:
                    pass
        _copy_profile_whitelist_to_claude_home(profile_dir, claude_home_dir)
        top_config = claude_home_dir / ".claude.json"
        if top_config.exists():
            shutil.copy2(top_config, workspace_dir / ".claude.json")
        _make_worker_owned(workspace_dir)

        host_workspace = HOST_BENCH_DATA / "workspaces" / run["id"]
        host_claude_home = HOST_BENCH_DATA / "workspaces" / run["id"] / ".claude-home"
        host_profile = HOST_BENCH_DATA / "profiles" / acc_name
        host_ca = HOST_BENCH_DATA / "ca"
        continue_capture_dirs = _resolve_capture_flows_dirs(run, ensure_exists=True)
        sidecar_volumes = {str(host_ca): {"bind": "/ca", "mode": "rw"}}
        sidecar_env = _sidecar_proxy_env(account)
        sidecar_env.update({
            "DNS_READY_HOST": DNS_READY_HOST,
            "SAVE_FULL_FLOWS": SAVE_FULL_FLOWS,
        })
        flows = (continue_capture_dirs[0] if continue_capture_dirs else
                 FLOWS_DIR / acc_name / str(run["task_id"]) / run["id"] / f"continue-{sid}")
        flows.mkdir(parents=True, exist_ok=True)
        sidecar_volumes[str(HOST_BENCH_DATA / flows.relative_to(BENCH_DATA))] = {"bind": "/flows", "mode": "rw"}
        source = f"continue:{sid}:{int(run.get('continue_generation') or 0)}"
        quota_env, quota_sidecar_volumes, quota_worker_volumes = self._quota_mounts(account, run["id"], source, flows)
        sidecar_env.update(quota_env)
        sidecar_volumes.update(quota_sidecar_volumes)
        if continue_capture_dirs:
            _flows_dir, host_flows = continue_capture_dirs
            # capture run 的继续会话仍是诊断链路，必须追加保存到原 run flows 目录。
            sidecar_volumes[str(host_flows)] = {"bind": "/flows", "mode": "rw"}
            sidecar_env.update({
                "SAVE_FULL_FLOWS": "1",
                "CAPTURE_FULL_HTTP": "1",
                "CAPTURE_MODE": "continue_full_http",
                "CAPTURE_SCOPE": "all",
                "CAPTURE_TARGETS": "anthropic.com,claude.com",
                "CAPTURE_MAX_BODY_BYTES": "0",
            })
        claude_code_version = _resolve_run_claude_code_version(
            run.get("claude_code_version")
        )
        if continue_capture_dirs:
            sidecar_env['CAPTURE_CONTEXT'] = capture_context_json(source, claude_code_version,
                run_id=run['id'], version_source=run.get('claude_code_version_source'))
        claude_effort_level = _resolve_run_claude_effort_level(
            run.get("claude_effort_level")
        )
        permission_mode = _resolve_capture_permission_mode(
            run.get("capture_permission_mode")
        )

        sidecar_id: Optional[str] = None
        worker_id: Optional[str] = None
        try:
            sidecar = self.client.containers.run(
                SIDECAR_IMAGE,
                name=sidecar_name,
                hostname=fp["hostname"],
                mac_address=fp["mac"],
                detach=True,
                auto_remove=False,
                cap_add=["NET_ADMIN"],
                devices=["/dev/net/tun:/dev/net/tun"],
                volumes=sidecar_volumes,
                environment=sidecar_env,
            )
            sidecar_id = sidecar.id
            _wait_sidecar_ready(self.client, sidecar_id)
            worker = self.client.containers.run(
                WORKER_IMAGE,
                name=worker_name,
                mem_limit=fp["mem"],
                memswap_limit=fp["mem"],
                detach=True,
                auto_remove=False,
                tty=True,
                stdin_open=True,
                network_mode=f"container:{sidecar_name}",
                volumes={
                    str(host_workspace): {"bind": "/workspace", "mode": "rw"},
                    str(host_claude_home): {"bind": f"{WORKER_HOME}/.claude", "mode": "rw"},
                    str(host_ca): {"bind": "/etc/mitm", "mode": "ro"},
                    **quota_worker_volumes,
                    **(
                        {str(host_profile): {"bind": "/mnt/profile", "mode": "rw"}}
                        if managed_oauth
                        else {}
                    ),
                },
                environment={
                    "WORKER_MODE": "login",
                    "USE_SIDECAR_DNS": "1",
                    "HOME": WORKER_HOME,
                    "ACC_NAME": acc_name,
                    "CLAUDE_CODE_VERSION": claude_code_version,
                    "CLAUDE_CODE_EFFORT_LEVEL": claude_effort_level,
                    "CLAUDE_PERMISSION_MODE": permission_mode,
                    "TZ": tz,
                    "LANG": fp["lang"],
                    "LC_ALL": fp["lang"],
                    "CONTINUE_SESSION_ID": session_id,
                    "CC2API_MANAGED_OAUTH": "1" if managed_oauth else "0",
                },
            )
            worker_id = worker.id
            return sidecar_id, worker_id
        except Exception:
            # 继续对话启动失败也要清掉已经起好的半成品容器，避免 run lock 残留。
            self.cleanup(sidecar_id, worker_id)
            raise

    def query_quota(self, account: dict) -> dict:
        """
        经账号代理查询 OAuth usage，v3 复用固定容器和原生 TLS。

        :param account: accounts 表行
        :return: 额度查询结果
        """
        if not account.get("upstream_socks5_host"):
            raise ValueError("account has no upstream proxy configured")
        if (account_runtime and cluster_service and account.get('cc2api_account_id') is None
                and cluster_service.store.assignment(account['id'])['kind'] == 'ssh'):
            if not cluster_runner or not cluster_runner.credentials:
                raise ValueError('所属节点的额度查询尚未准备')
            return _format_quota_result(cluster_runner.credentials.query_usage(account,owner_locked=True))
        if (account_runtime and cluster_service and account.get('cc2api_account_id') is not None
                and cluster_service.store.assignment(account['id'])['kind'] == 'ssh'):
            _sync_bound_account_credentials_locked(account, 600)
            usage = cc2api_client.refresh_usage(int(account['cc2api_account_id']))
            if usage.get('status') != 'ok':
                raise ValueError('所属节点额度查询未完成，请核对节点状态与账号凭据')
            return _format_quota_result(usage)
        if account_runtime:
            if account.get("cc2api_account_id") is None and _read_account_oauth_status(account["name"])["oauth_token_state"] in ("expiring", "expired"):
                self.refresh_account_oauth_token(account)
            row, container = account_runtime.ensure(account, prepare_sender=False)
            job = account_runtime.claim(row, account, f"quota:{uuid.uuid4().hex}")
            try:
                if account.get("cc2api_account_id") is not None:
                    # 查询入口已持有不可重入的 owner 锁，不能再次进入外层同步包装。
                    _sync_bound_account_credentials_locked(account, 600)
                account_runtime.sync_credentials(row, account)
                return _format_quota_result(self._exec_quota_probe(container.id))
            finally:
                # 只读查询没有 CLI 子进程或检查上下文，不重启原生 TLS 监听。
                account_runtime.release(job)
        sid = uuid.uuid4().hex[:12]
        sidecar_name = f"bench-quota-sidecar-{sid}"
        worker_name = f"bench-quota-worker-{sid}"
        acc_name = account["name"]
        fp = derive_fingerprint(acc_name)
        tz = _effective_account_timezone(account)
        temp_run_id = f"quota-{sid}"
        temp_workspace = WORKSPACES_DIR / temp_run_id
        temp_home = temp_workspace / ".claude-home"
        temp_workspace.mkdir(parents=True, exist_ok=True)
        CA_DIR.mkdir(parents=True, exist_ok=True)
        claude_code_version, _ = _resolve_account_cli_version(account)

        sidecar_id: Optional[str] = None
        worker_id: Optional[str] = None
        try:
            with _profile_lock(acc_name):
                _copy_profile_whitelist_to_claude_home(PROFILES_DIR / acc_name, temp_home)
                top_config = temp_home / ".claude.json"
                if top_config.exists():
                    shutil.copy2(top_config, temp_workspace / ".claude.json")
                _make_worker_owned(temp_workspace)
                sidecar = self.client.containers.run(
                    SIDECAR_IMAGE,
                    name=sidecar_name,
                    hostname=fp["hostname"],
                    mac_address=fp["mac"],
                    detach=True,
                    auto_remove=False,
                    cap_add=["NET_ADMIN"],
                    devices=["/dev/net/tun:/dev/net/tun"],
                    volumes={str(HOST_BENCH_DATA / "ca"): {"bind": "/ca", "mode": "rw"}},
                    environment={
                        **_sidecar_proxy_env(account),
                        "DNS_READY_HOST": DNS_READY_HOST,
                    },
                )
                sidecar_id = sidecar.id
                _wait_sidecar_ready(self.client, sidecar_id)
                worker = self.client.containers.run(
                    WORKER_IMAGE,
                    name=worker_name,
                    mem_limit=fp["mem"],
                    memswap_limit=fp["mem"],
                    detach=True,
                    auto_remove=False,
                    tty=True,
                    stdin_open=True,
                    network_mode=f"container:{sidecar_name}",
                    volumes={
                        str(HOST_BENCH_DATA / "workspaces" / temp_run_id): {"bind": "/workspace", "mode": "rw"},
                        str(HOST_BENCH_DATA / "workspaces" / temp_run_id / ".claude-home"): {"bind": f"{WORKER_HOME}/.claude", "mode": "rw"},
                        str(HOST_BENCH_DATA / "ca"): {"bind": "/etc/mitm", "mode": "ro"},
                    },
                    environment={
                        "WORKER_MODE": "login",
                        "USE_SIDECAR_DNS": "1",
                        "HOME": WORKER_HOME,
                        "ACC_NAME": acc_name,
                        "CLAUDE_CODE_VERSION": claude_code_version,
                        "CLAUDE_CODE_EFFORT_LEVEL": CLAUDE_CODE_EFFORT_LEVEL,
                        "TZ": tz,
                        "LANG": fp["lang"],
                        "LC_ALL": fp["lang"],
                    },
                )
                worker_id = worker.id
                raw = self._exec_oauth_refresh_probe(worker_id, version=claude_code_version)
                if raw.get("refreshed"):
                    refreshed_credentials = temp_home / ".credentials.json"
                    if refreshed_credentials.exists():
                        _copy_file_atomically(refreshed_credentials, PROFILES_DIR / acc_name / ".credentials.json")
                    else:
                        raw = {"error": "OAuth token 刷新后未生成 .credentials.json"}
                if not raw.get("error"):
                    raw = self._exec_quota_probe(worker_id, version=claude_code_version)
                workspace_top_config = temp_workspace / ".claude.json"
                if workspace_top_config.exists():
                    shutil.copy2(workspace_top_config, temp_home / ".claude.json")
                _copy_claude_home_config_to_profile(temp_home, PROFILES_DIR / acc_name)
            return _format_quota_result(raw)
        finally:
            self.cleanup(sidecar_id, worker_id)
            shutil.rmtree(temp_workspace, ignore_errors=True)


    def _exec_quota_probe(self, worker_id: str, version: Optional[str] = None) -> dict:
        """
        在 quota worker 中通过 OAuth usage API 读取额度。

        :param worker_id: quota worker 容器 ID
        :param version: 本次启动时已冻结的 CLI 版本。
        :return: usage API 原始 JSON，失败时返回 raw/error
        """
        script = QUOTA_PROBE_SCRIPT
        api = self.client.api
        ex = api.exec_create(
            account_runtime.job_for_container(worker_id)["row"]["container_id"] if account_runtime else worker_id,
            account_runtime.cli_command(["sh", "-c", script]) if account_runtime else ["sh", "-lc", script],
            stdout=True,
            stderr=True,
            user="1000" if account_runtime else WORKER_USER,
            environment=_claude_exec_env(not account_runtime, {"V3_NATIVE_USAGE": "1" if account_runtime else "0",
                "CLAUDE_CODE_VERSION": version or (_resolve_account_cli_version(account_runtime.job_for_container(worker_id)["account"])[0]
                    if account_runtime else effective_claude_code_version()),
                **(account_runtime.execution_environment(account_runtime.job_for_container(worker_id)["row"]) if account_runtime else {})}),
            workdir=WORKER_HOME,
        )
        raw = api.exec_start(ex["Id"])
        inspected = api.exec_inspect(ex["Id"])
        text = raw.decode("utf-8", errors="ignore").strip()
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return {"error": "quota probe returned non-json output", "raw": text}
        if inspected.get("ExitCode") not in (0, None) and not parsed.get("error"):
            parsed["error"] = f"quota probe failed with exit {inspected.get('ExitCode')}"
        return parsed

    def refresh_account_oauth_token(self, account: dict, *, force_refresh: bool = False) -> bool:
        """
        用账号代理刷新 OAuth access token，并回写账号 profile。

        :param account: accounts 表行
        :param force_refresh: 原凭据所有者确认401后强制刷新，不按剩余有效期跳过。
        :return: 发生刷新并成功回写时返回 True
        """
        if not _account_is_available(account):
            return False
        if not account.get("upstream_socks5_host"):
            raise ValueError("account has no upstream proxy configured")
        if account_runtime and cluster_runner and account.get('cc2api_account_id') is None and cluster_runner.routes(account):
            if cluster_runner.credentials is None:
                raise ValueError('所属节点的凭据维护所有者尚未就绪')
            return cluster_runner.credentials.refresh(account,force_refresh=force_refresh,
                refresh_buffer_sec=OAUTH_REFRESH_BUFFER_SEC,owner_locked=True)
        acc_name = account["name"]
        with _profile_lock(acc_name):
            status = _read_account_oauth_status(acc_name)
            if not force_refresh and status["oauth_token_state"] == "valid" and int(status.get("oauth_expires_in_sec") or 0) > OAUTH_REFRESH_BUFFER_SEC:
                return False
            if account_runtime:
                version, _ = _resolve_account_cli_version(account)
                source = f"oauth-refresh:{uuid.uuid4().hex}"
                row, container = account_runtime.ensure(account, prepare_sender=False)
                job = account_runtime.claim(row, account, source, exclusive=True)
                managed_refresh, refresh_known = False, False
                try:
                    account_runtime.sync_credentials(row, account)
                    if credential_ownership:
                        managed_refresh = credential_ownership.begin_local_refresh(account['id'], source)
                    context = {"NETWORK_INSPECTION_MODE": "passthrough", "QUOTA_SOURCE": source}
                    atomic_json(account_runtime._network_runtime(row) / "context.json", context)
                    account_runtime._configure_network_context(container, context)
                    raw = self._exec_oauth_refresh_probe(job["token"], use_mitm=False, force_refresh=force_refresh, version=version)
                    refresh_known = bool(raw.get('skipped') or raw.get('refreshed')
                        or (type(raw.get('status')) is int and 400 <= raw['status'] < 500))
                    if raw.get("skipped"):
                        return False
                    if raw.get("error"):
                        raise RuntimeError(str(raw["error"]))
                    credentials = account_runtime._root(row) / "home" / ".claude" / ".credentials.json"
                    if not credentials.exists():
                        raise RuntimeError("OAuth token 刷新后未生成 .credentials.json")
                    return True
                finally:
                    account_runtime.cleanup(job["token"])
                    if managed_refresh and refresh_known:
                        credential_ownership.finish_local_refresh(account['id'], source)
            sid = uuid.uuid4().hex[:12]
            sidecar_name = f"bench-oauth-refresh-sidecar-{sid}"
            worker_name = f"bench-oauth-refresh-worker-{sid}"
            fp = derive_fingerprint(acc_name)
            tz = _effective_account_timezone(account)
            temp_run_id = f"oauth-refresh-{sid}"
            temp_workspace = WORKSPACES_DIR / temp_run_id
            temp_home = temp_workspace / ".claude-home"
            temp_workspace.mkdir(parents=True, exist_ok=True)
            claude_code_version, _ = _resolve_account_cli_version(account)
            _copy_profile_whitelist_to_claude_home(PROFILES_DIR / acc_name, temp_home)
            top_config = temp_home / ".claude.json"
            if top_config.exists():
                shutil.copy2(top_config, temp_workspace / ".claude.json")
            _make_worker_owned(temp_workspace)
            CA_DIR.mkdir(parents=True, exist_ok=True)

            sidecar_id: Optional[str] = None
            worker_id: Optional[str] = None
            try:
                sidecar = self.client.containers.run(
                    SIDECAR_IMAGE,
                    name=sidecar_name,
                    hostname=fp["hostname"],
                    mac_address=fp["mac"],
                    detach=True,
                    auto_remove=False,
                    cap_add=["NET_ADMIN"],
                    devices=["/dev/net/tun:/dev/net/tun"],
                    volumes={str(HOST_BENCH_DATA / "ca"): {"bind": "/ca", "mode": "rw"}},
                    environment={
                        **_sidecar_proxy_env(account),
                        "DNS_READY_HOST": DNS_READY_HOST,
                    },
                )
                sidecar_id = sidecar.id
                _wait_sidecar_ready(self.client, sidecar_id)
                worker = self.client.containers.run(
                    WORKER_IMAGE,
                    name=worker_name,
                    mem_limit=fp["mem"],
                    memswap_limit=fp["mem"],
                    detach=True,
                    auto_remove=False,
                    tty=True,
                    stdin_open=True,
                    network_mode=f"container:{sidecar_name}",
                    volumes={
                        str(HOST_BENCH_DATA / "workspaces" / temp_run_id): {"bind": "/workspace", "mode": "rw"},
                        str(HOST_BENCH_DATA / "workspaces" / temp_run_id / ".claude-home"): {"bind": f"{WORKER_HOME}/.claude", "mode": "rw"},
                        str(HOST_BENCH_DATA / "ca"): {"bind": "/etc/mitm", "mode": "ro"},
                    },
                    environment={
                        "WORKER_MODE": "login",
                        "USE_SIDECAR_DNS": "1",
                        "HOME": WORKER_HOME,
                        "ACC_NAME": acc_name,
                        "CLAUDE_CODE_VERSION": claude_code_version,
                        "CLAUDE_CODE_EFFORT_LEVEL": CLAUDE_CODE_EFFORT_LEVEL,
                        "TZ": tz,
                        "LANG": fp["lang"],
                        "LC_ALL": fp["lang"],
                    },
                )
                worker_id = worker.id
                raw = self._exec_oauth_refresh_probe(worker_id, force_refresh=force_refresh, version=claude_code_version)
                if raw.get("skipped"):
                    return False
                if raw.get("error"):
                    raise RuntimeError(str(raw["error"]))
                refreshed_credentials = temp_home / ".credentials.json"
                if not refreshed_credentials.exists():
                    raise RuntimeError("OAuth token 刷新后未生成 .credentials.json")
                _copy_file_atomically(refreshed_credentials, PROFILES_DIR / acc_name / ".credentials.json")
                _copy_claude_home_config_to_profile(temp_home, PROFILES_DIR / acc_name)
                return True
            finally:
                self.cleanup(sidecar_id, worker_id)
                shutil.rmtree(temp_workspace, ignore_errors=True)


    def _exec_oauth_refresh_probe(self, worker_id: str, use_mitm: bool = True, *, force_refresh: bool = False,
                                  version: Optional[str] = None) -> dict:
        """
        在临时 worker 内使用 refreshToken 刷新 accessToken。

        :param worker_id: refresh worker 容器 ID
        :param use_mitm: 是否为当前 exec 显式注入 Recorder CA
        :param force_refresh: 已确认401时绕过有效期预检查。
        :param version: 本次维护启动时冻结的版本。
        :return: 刷新结果对象
        """
        script = OAUTH_REFRESH_SCRIPT
        api = self.client.api
        if account_runtime:
            job = account_runtime.job_for_container(worker_id)
            actual_worker = job["row"]["container_id"]
            command = account_runtime.cli_command(["sh", "-c", script])
            environment = _claude_exec_env(use_mitm, {
                "HOME": "/home/node",
                **account_runtime.execution_environment(job["row"]),
                "CLAUDE_CODE_VERSION": version or job.get("version") or _resolve_account_cli_version(job["account"])[0],
                "OAUTH_REFRESH_BUFFER_SEC": str(OAUTH_REFRESH_BUFFER_SEC),
                "OAUTH_FORCE_REFRESH": "1" if force_refresh else "0",
            })
            workdir = "/home/node"
        else:
            actual_worker = worker_id
            command = ["sh", "-lc", script]
            environment = _claude_exec_env(use_mitm, {
                "CLAUDE_CODE_VERSION": version or effective_claude_code_version(),
                "OAUTH_REFRESH_BUFFER_SEC": str(OAUTH_REFRESH_BUFFER_SEC),
                "OAUTH_FORCE_REFRESH": "1" if force_refresh else "0",
            })
            workdir = WORKER_HOME
        return execute_oauth_refresh_probe(api,actual_worker,command,environment,
            user="1000" if account_runtime else WORKER_USER,workdir=workdir)


# ============== Login 会话管理 ==============
# OAuth 必须走 PTY（`claude auth login` 拒绝非 TTY 输入），所以在 worker 容器里
# `docker exec -it claude auth login`，把 PTY socket 桥到浏览器 xterm.js WebSocket。
# OAuth 流量必须走 sidecar（账号绑 IP），否则后续 API 调用会因换 IP 被风控。
_ACC_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]+$")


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
        self.created_at = time.time()
        self.proxy = proxy
        self.profile_dir = profile_dir
        self.force_reauth = force_reauth
        self.committed = False
        self.home = WORKER_HOME
        self.version = _resolve_run_claude_code_version(version)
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
        self.created_at = time.time()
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
        if not account_runtime:
            return
        with self._lock:
            expired = [sid for sid, session in self.sessions.items()
                if session.phase in ("preparing", "authorizing", "ended", "ready_to_submit")
                and time.time() >= (session.remote_expires_at or session.created_at + int(os.environ.get("V3_LOGIN_TTL_SECONDS", "1800")))]
            self.completed = {sid: value for sid, value in self.completed.items() if value["expires_at"] > time.time()}
        for sid in expired:
            try:
                session = self.get(sid)
                if session:
                    with _oauth_owner_lock(session.name):
                        self.cleanup(sid)
            except Exception:
                # AccountRuntime 已将不能证明收口的环境隔离；继续清理其它会话。
                pass

    def cleanup_stale(self) -> None:
        """启动时调用：清掉上次 orchestrator 进程残留的 bench-login-* 容器"""
        if account_runtime:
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
                row=_remote_session_logins(session).find(sid)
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
        if not _ACC_NAME_RE.match(name):
            raise ValueError(
                "invalid account name: must match [a-zA-Z0-9_-]+"
            )
        # v3 时区来自显式账号配置，不能再把账号名 hash 当作设备画像来源。
        tz = _normalize_account_timezone(timezone) if account_runtime else _effective_account_timezone(name, timezone)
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
            if account_runtime:
                connection = get_db()
                try:
                    existing = connection.execute("SELECT * FROM accounts WHERE name=?", (name,)).fetchone()
                    environment = connection.execute("SELECT * FROM account_environments WHERE name=?", (name,)).fetchone()
                finally:
                    connection.close()
                account = dict(existing) if existing else {"name": name}
                _guard_remote_draft_name(name)
                remote_draft=_remote_draft_record(dict(environment)) if environment else None
                if remote_draft is not None and not (existing and remote_draft['phase']=='closed'
                        and remote_draft['saved_account_id']==existing['id']):
                    raise ValueError('该名称已有节点登录草稿，请使用继续登录或重新登录')
                if node_id is not None:
                    if type(node_id) is not int or node_id<=0 or cluster_service is None:
                        raise ValueError('所选登录节点无效或节点服务尚未就绪')
                    selected=cluster_service.store.get(node_id)
                    if existing:
                        raise ValueError('已有账号请使用原节点登录或节点迁移入口')
                    if selected['kind']=='ssh':
                        if environment:
                            raise ValueError('该名称已有本机登录草稿，请先继续或删除原草稿')
                        return self._start_remote_draft(node_id,name,sid,proxy,tz,version)
                remote_logins=_remote_account_logins(account) if existing else None
                if remote_logins is not None:
                    if not force_reauth:
                        raise ValueError('已有节点账号需要使用明确重授权入口')
                    version,_=_resolve_account_cli_version(account,version)
                    row=remote_logins.start(account,sid,version,ttl=int(os.environ.get('V3_LOGIN_TTL_SECONDS','1800')),owner_locked=True)
                    return self._remote_session(row)
                if environment:
                    pending = _login_drafts().record(dict(environment))
                    if pending["phase"] in ("deleting", "submitting"):
                        raise ValueError("原登录仍在清理或保存，请先完成原草稿操作")
                binding_id = account.get("cc2api_account_id")
                configuration = cc2api_client._request("GET", f"/admin/runtime/accounts/{binding_id}/config") if binding_id is not None else None
                account.update(upstream_proxy_scheme=proxy.get("scheme"),
                    upstream_socks5_host=proxy.get("host"), upstream_socks5_port=proxy.get("port"),
                    upstream_socks5_user=proxy.get("user"), upstream_socks5_pass=proxy.get("pass"),
                    timezone=tz if timezone is not None else account.get("timezone"))
                version, _ = _resolve_account_cli_version(account, version)
                if not existing:
                    drafts = _login_drafts()
                    draft_row = account_runtime._row(name, timezone=tz)
                    record = drafts.guard(draft_row)
                    if record["phase"] == "deleting":
                        raise ValueError("草稿正在清理，请先完成删除")
                    drafts.save(draft_row, sid=sid, generation=uuid.uuid4().hex, phase="preparing",
                        version=version, created_at=time.time(), home=f"/home/node/.v3-login/{sid}" if force_reauth else "/home/node")
                    draft_registered = True
                if binding_id is not None and credential_ownership:
                    credential_ownership.begin_reauth(account, sid)
                row, container, profile, home = account_runtime.begin_login(sid, account, version, force_reauth)
                session = LoginSession(sid, name, container.id, container.id, proxy, profile, force_reauth, version)
                session.home, session.version = home, version
                if draft_row:
                    record = drafts.save(row, phase="authorizing")
                    session.environment_id, session.draft_generation = row["environment_id"], record["generation"]
                if binding_id is not None:
                    session.account_id, session.binding_id = int(account["id"]), int(binding_id)
                    session.identity = {key: configuration.get(key) for key in ("email", "account_uuid", "organization_uuid")}
                    session.commit_context = account_runtime.login_commit_context(session)
                with self._lock:
                    self.sessions[sid] = session
                return session
            actual_host_profile = HOST_BENCH_DATA / "profiles" / name
            actual_local_profile = BENCH_DATA / "profiles" / name
            connection = get_db()
            try:
                existing = connection.execute("SELECT * FROM accounts WHERE name=?", (name,)).fetchone()
            finally:
                connection.close()
            claude_code_version, _ = _resolve_account_cli_version(dict(existing) if existing else {}, version)
            actual_local_profile.mkdir(parents=True, exist_ok=True)
            _persist_default_claude_settings(actual_local_profile)
            _persist_default_claude_top_config(actual_local_profile)
            if force_reauth:
                # 重授权不能直接删除真实 profile 里的旧凭据；用户取消时历史账号仍要可用。
                # 因此给登录容器挂一个一次性 profile 副本，并移除副本里的 credentials，
                # 迫使 `claude auth login` 进入 OAuth 流程，commit 成功后再白名单覆盖回真实 profile。
                local_profile = BENCH_DATA / "login-sessions" / sid / "profile"
                host_profile = HOST_BENCH_DATA / "login-sessions" / sid / "profile"
                shutil.rmtree(local_profile.parent, ignore_errors=True)
                local_profile.mkdir(parents=True, exist_ok=True)
                _copy_profile_whitelist_to_claude_home(actual_local_profile, local_profile)
                try:
                    (local_profile / ".credentials.json").unlink()
                except FileNotFoundError:
                    pass
                _persist_default_claude_settings(local_profile)
                _persist_default_claude_top_config(local_profile)
            else:
                host_profile = actual_host_profile
                local_profile = actual_local_profile
            CA_DIR.mkdir(parents=True, exist_ok=True)
            host_ca = HOST_BENCH_DATA / "ca"

            sidecar_name = f"bench-login-sidecar-{sid}"
            worker_name = f"bench-login-worker-{sid}"
            sidecar_id: Optional[str] = None
            worker_network: str = "bridge"
            # login 模式与 task 模式共用同一派生指纹；TZ 使用同一套显式优先规则，
            # 确保 OAuth 时和后续 API 调用在 Anthropic 端看起来是同一台机器。
            fp = derive_fingerprint(name)

            # 有代理才起 sidecar；没填的话直走宿主默认网络（用户自担风险）
            if proxy.get("host"):
                sidecar_env = _sidecar_proxy_env(proxy)
                sidecar_env["DNS_READY_HOST"] = DNS_READY_HOST
                sidecar = self.client.containers.run(
                    SIDECAR_IMAGE,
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
                _wait_sidecar_ready(self.client, sidecar_id)
                worker_network = f"container:{sidecar_name}"

            # worker：login 模式，profile 目录直接 rw 挂到 node 用户 HOME。
            # hostname 注入条件:network_mode=container:xxx 时 Docker 拒绝
            # 同时传 hostname(会继承 sidecar 的);只在 bridge 模式自己设。
            # MAC 同样:有 sidecar 时由 sidecar 决定,bridge 模式我们控不了。
            # mem_limit 与 task 模式一致,确保 login 时 Anthropic 看到的
            # constrainedMemory 跟后续 task 时是同一台机器。
            _make_worker_owned(local_profile)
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
                    str(host_profile): {"bind": f"{WORKER_HOME}/.claude", "mode": "rw"},
                    str(host_ca): {"bind": "/etc/mitm", "mode": "ro"},
                },
                "environment": {
                    "WORKER_MODE": "login",
                    "USE_SIDECAR_DNS": "1" if sidecar_id else "0",
                    "HOME": WORKER_HOME,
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
            worker = self.client.containers.run(WORKER_IMAGE, **worker_kwargs)

            session = LoginSession(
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
                        account_runtime.cleanup(account_runtime.execution_token(container.id, f"login:{sid}"))
                    drafts.save(draft_row, phase="interrupted")
            finally:
                with self._lock:
                    self._name_locks.pop(name, None)
            if force_reauth:
                shutil.rmtree(BENCH_DATA / "login-sessions" / sid, ignore_errors=True)
            raise

    def _start_remote_draft(self, node_id, name, sid, proxy, timezone, version):
        """首次新建先冻结节点与NULL环境，再沿具体协调器准备原登录。"""
        if cluster_draft_logins is None or cluster_draft_logins.prepare_admission is None:
            raise ValueError('节点草稿登录服务尚未就绪')
        node=cluster_service.store.get(node_id)
        prepared=json.loads(node['preparation_json'] or '{}')
        if (not node['enabled'] or prepared.get('state')!='prepared'
                or prepared.get('release')!=cluster_draft_logins.ledger.release):
            raise ValueError('所选节点需要先启用并完成同批组件准备')
        with _profile_lock(name):
            drafts=_login_drafts()
            row=account_runtime._row(name,timezone=timezone)
            drafts.guard(row)
            profile=PROFILES_DIR/name
            drafts._safe_tree(profile,PROFILES_DIR)
            _persist_default_claude_settings(profile)
            _persist_default_claude_top_config(profile)
            version,_=_resolve_account_cli_version({},version)
            files={filename:(profile/filename).read_text(encoding='utf-8') for filename in ('.claude.json','settings.json')
                if (profile/filename).is_file()}
            try:
                settings=DraftLoginSettings(name=name,timezone=json.loads(row['fingerprint_json'])['tz'],upstream_proxy_scheme=proxy.get('scheme') or 'socks5',
                    upstream_socks5_host=proxy.get('host') or '',upstream_socks5_port=proxy.get('port') or 1080,
                    upstream_socks5_user=proxy.get('user') or '',upstream_socks5_pass=proxy.get('pass') or '')
                work=DraftLoginWork(id=uuid.uuid4().hex,sid=sid,environment_id=row['environment_id'],name=name,
                    draft_generation=uuid.uuid4().hex,version=version,home='/home/node/.v3-login/'+sid,
                    preparation_sha256=draft_preparation_sha256(settings,row['fingerprint_json'],files),
                    expires_at=int(time.time())+int(os.environ.get('V3_LOGIN_TTL_SECONDS','1800')))
                preparation=DraftLoginPreparation(node_key=node['node_key'],work=work,settings=settings,
                    fingerprint_json=row['fingerprint_json'],profile_files=files)
            except (ValueError,TypeError):
                raise ValueError('节点草稿配置无效，请检查名称、代理、时区和版本') from None
            drafts.save(row,sid=sid,generation=work.draft_generation,phase='preparing',version=version,
                home=work.home,created_at=time.time(),node_id=node_id,node_key=node['node_key'],
                node_name=node['name'],node_prepare_intent=False)
        try:
            operation=cluster_draft_logins.start(node_id,preparation,owner_locked=True)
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
        rows=[row for coordinator in (cluster_logins,cluster_bound_logins,cluster_draft_logins) if coordinator is not None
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
        coordinator=cluster_bound_logins if scope.gateway_account_id is not None else cluster_logins
        if coordinator is None:
            raise ValueError('原节点登录协调器尚未就绪')
        if row['phase']=='closed':
            connection=get_db()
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
        session=LoginSession(work['sid'],account['name'],None,'remote-account-login:'+operation,proxy,
            BENCH_DATA/'remote-login-sessions'/operation/'unavailable',True,work['version'])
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
        if cluster_draft_logins is None:
            raise ValueError('原节点草稿协调器尚未就绪')
        preparation=cluster_draft_logins.preparation(row)
        work,settings=preparation.work,preparation.settings
        proxy={'scheme':settings.upstream_proxy_scheme,'host':settings.upstream_socks5_host,
            'port':settings.upstream_socks5_port,'user':settings.upstream_socks5_user,'pass':settings.upstream_socks5_pass}
        session=LoginSession(work.sid,work.name,None,'remote-draft-login:'+work.id,proxy,
            BENCH_DATA/'remote-login-sessions'/work.id/'unavailable',True,work.version)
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
            status=_remote_session_logins(s).status(s.remote_operation)
            return {'loggedIn':status.get('credentials_ready') is True,'authMethod':status.get('auth_method')}
        if account_runtime:
            result = account_runtime.exec_cli(account_runtime.execution_token(s.worker_id, f"login:{s.sid}"),
                ["claude", "auth", "status"], s.home, s.version)
            try:
                return json.loads(result.output)
            except (ValueError, TypeError):
                return {"loggedIn": False}
        api = self.client.api
        ex = api.exec_create(
            s.worker_id, ["claude", "auth", "status"],
            stdout=True, stderr=True,
            user=WORKER_USER,
            environment=_claude_exec_env(s.sidecar_id is not None, {"CLAUDE_CODE_VERSION": s.version}),
            workdir=WORKER_HOME,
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
            user=WORKER_USER,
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
        path = BENCH_DATA / "profiles" / s.name / ".claude.json"
        path.write_text(text, encoding="utf-8")
        _persist_default_claude_top_config(path.parent)
        _make_worker_owned(path)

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
        dst_profile = BENCH_DATA / "profiles" / s.name
        dst_profile.mkdir(parents=True, exist_ok=True)
        for name in (".credentials.json", "settings.json"):
            src = s.profile_dir / name
            if not src.exists() or not src.is_file():
                continue
            dst = dst_profile / name
            if src.resolve() != dst.resolve():
                shutil.copy2(src, dst)
            _make_worker_owned(dst)

    def cleanup(self, sid: str) -> None:
        with self._lock:
            s = self.sessions.get(sid)
        if not s:
            return
        if s.remote_operation:
            _remote_session_logins(s).cancel(s.remote_operation,owner_locked=True)
            with self._lock:
                s.phase='cancelled'
                self.sessions.pop(sid,None)
                if self._name_locks.get(s.name)==sid:
                    self._name_locks.pop(s.name)
            return
        if account_runtime:
            account_runtime.cleanup(account_runtime.execution_token(s.worker_id, f"login:{sid}"))
            if s.binding_id is not None:
                pending_lease = cc2api_client._request("GET", f"/admin/runtime/accounts/{s.binding_id}/lease").get("lease")
                if pending_lease:
                    account_runtime.reconcile(s.commit_context["environment_id"])
                    if cc2api_client._request("GET", f"/admin/runtime/accounts/{s.binding_id}/lease").get("lease"):
                        raise ValueError("登录维护门禁仍需对账")
                s.commit_context["path"].unlink(missing_ok=True)
                if credential_ownership:
                    credential_ownership.close_reauth(s.account_id, s.sid)
            if s.force_reauth:
                # 未提交草稿取消保留已写入产物；完整删除走独立归属校验路径。
                if not s.environment_id:
                    shutil.rmtree(s.profile_dir.parent, ignore_errors=True)
            if s.environment_id:
                drafts = _login_drafts()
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
        connection = get_db()
        try:
            row = connection.execute("SELECT * FROM accounts WHERE id=? AND deleted_at IS NULL", (session.account_id,)).fetchone()
        finally:
            connection.close()
        if not row or row["name"] != session.name or row["cc2api_account_id"] != session.binding_id:
            raise ValueError("原关联账号已改变，不能提交重授权")
        blocker = _oauth_owner_transition_blocker(dict(row), session.sid)
        if blocker:
            raise ValueError(f"账号仍有活动工作：{blocker}")
        path = session.commit_context["path"]
        snapshot = None
        if path.exists():
            record = json.loads(path.read_text())
            snapshot = cc2api_client.import_status(session.binding_id, record["operation_id"])
        else:
            status = self.auth_status(session.sid)
            if not status.get("loggedIn"):
                raise ValueError("尚未登录，请先在终端完成授权")
            session.auth_method = status.get("authMethod")
            identity = _read_bench_profile_identity(session.name, session.profile_dir, session.profile_dir.parent / ".claude.json")
            if session.identity.get("account_uuid") and not identity.get("account_uuid"):
                raise ValueError("新登录缺少账号 UUID，不能使用旧身份替代")
            _validate_cc2api_identity(identity, session.identity)
            if _normalize_identity_value(identity["email"]) != _normalize_identity_value(session.identity.get("email")):
                raise ValueError("新登录邮箱与原关联账号不匹配")
            organization = _normalize_identity_value(session.identity.get("organization_uuid"))
            if organization and organization != _normalize_identity_value(identity.get("organization_uuid")):
                raise ValueError("新登录组织与原关联账号不匹配")
            context = account_runtime.login_commit_context(session)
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
            snapshot = cc2api_client.import_credentials(session.binding_id, session.import_payload)
        with _profile_lock(session.name):
            account_runtime.finish_bound_login(record, snapshot)
        result = {"id": session.account_id, "name": session.name, "auth_method": record.get("auth_method"),
            "cc2api_account_id": session.binding_id, "credentials_synced": True}
        try:
            account_runtime.login_commit_context(session)
        except ValueError:
            account_runtime.reconcile(record["environment_id"])
            if path.exists():
                raise ValueError("凭据已同步，但登录维护仍需对账") from None
        self.cleanup(session.sid)
        session.phase, session.import_payload = "committed", None
        with self._lock:
            self.completed[session.sid] = {"result": result, "expires_at": time.time() + 1800}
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
            with _oauth_owner_lock(session.name):
                if self.get(session.sid) is not session:
                    continue
                if session.binding_id is None:
                    drafts = _login_drafts()
                    row = drafts.row(environment_id)
                    if not row or row["account_id"] is not None or row["state"] != "stopped":
                        continue
                    record = drafts.guard(row, session.draft_generation)
                    if (record.get("sid") != session.sid or account_runtime.environment_jobs(environment_id)
                        or (account_runtime._root(row) / "runtime" / "execution.json").exists()):
                        continue
                    # 只收口本代已停止的未绑定会话，不让旧名称占用挡住恢复/重登。
                    self.cleanup(session.sid)
                    continue
                if account_runtime.environment_jobs(environment_id) or session.commit_context["path"].exists():
                    continue
                snapshot = cc2api_client.import_status(session.binding_id, session.import_payload["operation_id"]) if session.import_payload else None
                self.cleanup(session.sid)
                if snapshot is not None:
                    with self._lock:
                        self.completed[session.sid] = {"expires_at": time.time() + 1800, "result": {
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
        if account_runtime:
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
        policy = _account_run_window(account)
        if not policy["allowed"]:
            raise ValueError(_window_message(policy))
        if login_manager and login_manager.has_active_name(str(account["name"])):
            raise ValueError("账号正在重新授权，请完成后再继续对话")
        session_id = _find_latest_claude_session_id(run["id"])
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
            permission_mode = _resolve_capture_permission_mode(
                run.get("capture_permission_mode")
            )
            if quota_guard and quota_guard.snapshot(account).get("account_error"):
                raise ValueError("账号存在永久认证异常，需先人工核实")
            source = f"continue:{sid}:0"
            sidecar_id, worker_id = None, None
            if not quota_guard or quota_guard.admit(account, source):
                if account.get("cc2api_account_id") is not None:
                    _sync_bound_account_credentials_locked(account, 2400)
                # 凭据准备有外部等待，入场检查通过后仍可能跨过关窗边界。
                policy = _account_run_window(account)
                if not policy["allowed"]:
                    unstarted_admission = True
                    raise ValueError(_window_message(policy))
                sidecar_id, worker_id = self.runner.start_continue(sid, run, account, session_id)
            session = ContinueSession(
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
            session.identity = _quota_identity(account) if quota_guard else ""
            session.quota = quota_guard.snapshot(account) if quota_guard else {}
            with self._lock:
                self.sessions[sid] = session
                if run.get("run_kind") == "capture":
                    if worker_id:
                        self._capture_started_at = time.time()
                    else:
                        session.resume_not_before = time.time() + 900
            return session
        except Exception:
            if quota_guard:
                quota_guard.release(account, f"continue:{sid}:0", unstarted=unstarted_admission)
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
            remote = bool(s and cluster_continues and cluster_continues.handles(s.worker_id))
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
            if quota_guard and not remote:
                conn = get_db()
                try:
                    account_row = conn.execute("SELECT * FROM accounts WHERE id=?", (s.account_id,)).fetchone()
                finally:
                    conn.close()
                if account_row:
                    quota_guard.consume(dict(account_row))
                    quota_guard.release(dict(account_row), f"continue:{s.sid}:{s.generation}")
        if not account_runtime:
            conn = get_db()
            try:
                row = conn.execute(
                    "SELECT name FROM accounts WHERE id=?",
                    (s.account_id,),
                ).fetchone()
                if row:
                    _copy_claude_home_whitelist_to_profile(
                        WORKSPACES_DIR / s.run_id / ".claude-home",
                        PROFILES_DIR / row["name"],
                    )
            finally:
                conn.close()
            workspace_top_config = WORKSPACES_DIR / s.run_id / ".claude.json"
            claude_home_top_config = WORKSPACES_DIR / s.run_id / ".claude-home" / ".claude.json"
            if claude_home_top_config.exists():
                try:
                    shutil.copy2(claude_home_top_config, workspace_top_config)
                    _make_worker_owned(workspace_top_config)
                except OSError:
                    pass
        with self._lock:
            if self._run_locks.get(s.run_id) == sid:
                del self._run_locks[s.run_id]

    def _suspend_quota(self, session: ContinueSession, account: dict) -> None:
        source = f"continue:{session.sid}:{session.generation}"
        session.status = "quota_wait"
        session.quota = quota_guard.snapshot(account)
        if session.run.get("run_kind") == "capture":
            session.resume_not_before = time.time() + 900
        self.runner.persist_worker_profile(session.worker_id)
        # 若删除失败，保留原 ID；下轮重试，绝不启动第二份执行。
        if account_runtime:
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
        quota_guard.release(account, source)
        session.generation += 1

    def _apply_control(self, session: ContinueSession, account: dict) -> bool:
        source = f"continue:{session.sid}:{session.generation}"
        try:
            payload = _read_quota_control(session.run_id, source)
        except (OSError, ValueError):
            payload = {}
        if payload is None:
            return False
        if isinstance(payload, dict) and payload.get("source") == source and payload.get("status") == "quota_wait":
            quota_guard.record_control_state(account, source, payload)
            if quota_guard.snapshot(account).get("account_error"):
                session.quota = quota_guard.snapshot(account)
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
                if not account.get("enabled") or _quota_identity(account) != session.identity:
                    self.cleanup(session.sid)
                    continue
                source = f"continue:{session.sid}:{session.generation}"
                session.run_window = _account_run_window(account)
                if quota_guard.snapshot(account).get("account_error"):
                    session.quota = quota_guard.snapshot(account)
                    self.cleanup(session.sid)
                    continue
                if session.status == "running" and self._apply_control(session, account):
                    continue
                if session.status != "quota_wait":
                    continue
                session.quota = quota_guard.snapshot(account)
                if session.worker_id or session.sidecar_id:
                    self._suspend_quota(session, account)
                    continue
                if not session.connected or time.time() < session.resume_not_before:
                    continue
                if session.run.get("run_kind") == "capture" and not quota_guard.capture_resume_ready(session.run_id):
                    continue
                with _oauth_owner_lock(str(account["name"])):
                    conn = get_db()
                    try:
                        current = _get_available_account(conn, session.account_id)
                        original = conn.execute("SELECT deleted_at FROM runs WHERE id=?", (session.run_id,)).fetchone()
                    finally:
                        conn.close()
                    if not current or not original or original["deleted_at"] is not None:
                        self.cleanup(session.sid)
                        continue
                    account = dict(current)
                    session.run_window = _account_run_window(account)
                    if not session.run_window["allowed"]:
                        continue
                    if not quota_guard.admit(account, source):
                        continue
                    try:
                        if account.get("cc2api_account_id") is not None:
                            _sync_bound_account_credentials_locked(account, 2400)
                        # 保留原等待会话，并退还尚未发起执行的恢复机会。
                        session.run_window = _account_run_window(account)
                        if not session.run_window["allowed"]:
                            quota_guard.release(account, source, unstarted=True)
                            continue
                        run = {**session.run, "continue_generation": session.generation}
                        session.sidecar_id, session.worker_id = self.runner.start_continue(
                            session.sid, run, account, session.session_id)
                        session.status = "running"
                        if session.run.get("run_kind") == "capture":
                            with self._lock:
                                self._capture_started_at = time.time()
                    except Exception:
                        # 非额度失败遵循失败收口，不在后台反复重建或重试认证。
                        quota_guard.release(account, source)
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
            conn = get_db()
            try:
                row = _get_available_account(conn, session.account_id)
            finally:
                conn.close()
            if row is None:
                self.cleanup(session.sid)
                return False
            account = dict(row)
            session.run_window = _account_run_window(account)
            if not session.run_window["allowed"]:
                return False
            if quota_guard:
                quota_guard.consume(account)
                if self._apply_control(session, account):
                    return False
                state = quota_guard.snapshot(account)
                if state["blocked"] or (state["retry_ready"] and state["recovery_source"] != f"continue:{session.sid}:{generation}"):
                    self._suspend_quota(session, account)
                    return False
            raw.send(data)
            return True


def _oauth_refresh_error_summary(error: object) -> str:
    """
    把后台 OAuth 刷新异常收敛成不含凭据的安全摘要。

    :param error: 原始异常或错误对象
    :return: 仅包含固定错误类别、HTTP 状态、OAuth 错误码和 retry-after 的摘要
    """
    raw = str(error)
    parts = ["OAuth token 刷新失败"]
    status_match = re.search(r"\bHTTP\s+(\d{3})\b", raw, re.IGNORECASE)
    if status_match:
        parts.append(f"HTTP {status_match.group(1)}")
    code_match = re.search(
        r"\b(invalid_scope|invalid_grant|invalid_request|temporarily_unavailable|"
        r"server_error|unsupported_grant_type)\b",
        raw,
        re.IGNORECASE,
    )
    if code_match:
        parts.append(code_match.group(1).lower())
    retry_match = re.search(r"\bretry_after_sec=(\d+)\b", raw, re.IGNORECASE)
    if retry_match:
        parts.append(f"retry_after_sec={retry_match.group(1)}")
    if len(parts) == 1:
        lowered = raw.lower()
        if "refresh token" in lowered and ("为空" in raw or "missing" in lowered):
            parts.append("refresh_token_missing")
        elif ".credentials.json" in raw or "claudeaioauth" in lowered:
            parts.append("credentials_invalid")
        elif "upstream proxy" in lowered:
            parts.append("proxy_missing")
        elif "响应不是 json" in raw.lower() or "缺少 access_token" in raw.lower():
            parts.append("invalid_response")
        else:
            parts.append("internal_error")
    return "; ".join(parts)


def _record_oauth_refresh_attempt(
    account_id: int,
    status: str,
    error: Optional[str] = None,
) -> None:
    """
    持久化未绑定账号最后一次真实 OAuth 刷新尝试的安全状态。

    :param account_id: accounts.id
    :param status: `success` 或 `failed`
    :param error: 已脱敏错误摘要；成功时传 None
    :return: None
    """
    if status not in {"success", "failed"}:
        raise ValueError("OAuth 刷新状态无效")
    with _db_lock:
        conn = get_db()
        try:
            with conn:
                conn.execute(
                    "UPDATE accounts SET oauth_refresh_last_attempt_at=?, "
                    "oauth_refresh_last_status=?, oauth_refresh_last_error=? "
                    "WHERE id=? AND cc2api_account_id IS NULL AND deleted_at IS NULL",
                    (time.time(), status, error if status == "failed" else None, account_id),
                )
        finally:
            conn.close()


class OAuthRefreshScheduler:
    """后台定时刷新账号 OAuth access token。"""

    def __init__(self, runner: Runner) -> None:
        self.runner = runner
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        """
        启动后台刷新线程。

        :return: None
        """
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def cleanup_stale(self) -> None:
        """
        启动时清掉上次残留的 bench-oauth-refresh-* 容器。

        :return: None
        """
        if account_runtime:
            return
        try:
            for c in self.runner.client.containers.list(
                all=True, filters={"name": "bench-oauth-refresh-"}
            ):
                try:
                    c.remove(force=True)
                except Exception:
                    pass
        except Exception:
            pass

    def stop(self) -> None:
        """
        请求后台刷新线程停止。

        :return: None
        """
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3)

    def _loop(self) -> None:
        # 启动后立即 tick 一次，避免服务重启时 profile 已过期还要等 60 秒。
        while not self._stop.is_set():
            try:
                self._tick()
            except Exception:
                # 任意一次 tick 的意外异常都不能永久杀死后台刷新线程。
                pass
            self._stop.wait(OAUTH_REFRESH_INTERVAL_SEC)

    @background_activity
    def _tick(self) -> None:
        conn = get_db()
        try:
            rows = conn.execute(
                "SELECT * FROM accounts WHERE enabled=1 AND deleted_at IS NULL ORDER BY id"
            ).fetchall()
            accounts = [dict(r) for r in rows]
        except Exception:
            return
        finally:
            conn.close()
        for account in accounts:
            if self._stop.is_set():
                return
            with _oauth_owner_lock(str(account["name"])):
                conn = get_db()
                try:
                    try:
                        current_row = _get_available_account(conn, int(account["id"]))
                        if not current_row:
                            continue
                        current = dict(current_row)
                    except Exception:
                        # 单账号重读失败时跳过本账号，后续账号仍需继续扫描。
                        continue
                finally:
                    conn.close()
                if credential_ownership:
                    ownership = credential_ownership.state(current['id'])
                    if ownership and ownership['phase'] != 'ready':
                        try:
                            if ownership['input']['direction'] == 'reauth':
                                credential_ownership.close_reauth(current['id'])
                            else:
                                credential_ownership.resume(current)
                        except Exception:
                            # 结果不明仍保留持久维护；本轮不能降级为本地 RT 刷新。
                            pass
                        continue
                if current.get("cc2api_account_id") is not None:
                    try:
                        _sync_bound_account_credentials_locked(
                            current,
                            OAUTH_REFRESH_BUFFER_SEC,
                        )
                    except Exception:
                        # cc2api 是绑定账号唯一凭据所有者；同步失败时不能降级成本地 RT 刷新。
                        pass
                    continue
                try:
                    needs_refresh = self._needs_refresh(current["name"], account=current)
                except Exception:
                    continue
                if not needs_refresh:
                    continue
                try:
                    refreshed = self.runner.refresh_account_oauth_token(current)
                except Exception as exc:
                    # 本地 RT 刷新也持有 owner lock，避免首次绑定读取到轮换前的旧 RT。
                    try:
                        _record_oauth_refresh_attempt(
                            int(current["id"]),
                            "failed",
                            _oauth_refresh_error_summary(exc),
                        )
                    except Exception:
                        # 状态落库失败不能覆盖原刷新异常或中断后续账号。
                        pass
                    continue
                if refreshed:
                    try:
                        _record_oauth_refresh_attempt(int(current["id"]), "success")
                    except Exception:
                        pass

    def _needs_refresh(self, account_name: str, *, account: dict | None = None) -> bool:
        """
        判断账号 access token 是否缺失、已过期或 10 分钟内过期。

        :param account_name: accounts.name 字段
        :param account: 已重读的账号行，远程账号从Node只读观察判断。
        :return: 需要刷新时返回 True
        """
        status = _account_oauth_status(account, observe=True) if account is not None else _read_account_oauth_status(account_name)
        if status["oauth_token_state"] in {"missing", "expired", "expiring", "invalid"}:
            return True
        expires_in = status.get("oauth_expires_in_sec")
        return isinstance(expires_in, int) and expires_in <= OAUTH_REFRESH_BUFFER_SEC


def _find_latest_claude_session_id(run_id: str) -> Optional[str]:
    """
    从 run workspace 中找到最近的 Claude session jsonl。

    :param run_id: runs.id
    :return: session id，找不到则 None
    """
    if cluster_runner and cluster_runner.for_run(run_id) is not None:
        if project_iterations and project_iterations.run_context(run_id):
            return project_iterations.latest_native_session(run_id,BENCH_DATA/'missing-run-session'/run_id)
        return cluster_runner.latest_session(run_id)
    base = account_runtime.run_session_path(run_id) if account_runtime else (
        WORKSPACES_DIR / run_id / ".claude-home" / "projects"
    )
    if project_iterations and project_iterations.run_context(run_id):
        return project_iterations.latest_native_session(run_id, base)
    if not base.exists():
        return None
    files = [p for p in (base.glob("*.jsonl") if account_runtime else base.glob("*/*.jsonl")) if p.is_file()]
    try:
        baseline_path = account_runtime.run_artifact_path(run_id, "session-baseline.json") if account_runtime else (
            WORKSPACES_DIR / run_id / ".bench-session-baseline.json"
        )
        baseline = json.loads(baseline_path.read_text())
        files = [p for p in files if (account_runtime or p.parent.name == "-workspace")
            and p.stat().st_size > int(baseline.get(p.name, 0))]
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    if not files:
        return None
    latest = max(files, key=lambda p: p.stat().st_mtime)
    return latest.stem


def _aggregate_claude_session_usage(run_id: str) -> dict[str, int | bool]:
    """
    从 Claude session JSONL 聚合 usage，作为 sidecar stats 缺失时的回退来源。

    :param run_id: runs.id
    :return: token / 请求数 / 可用性聚合结果
    """
    if cluster_runner and cluster_runner.for_run(run_id) is not None:
        if project_iterations and project_iterations.run_context(run_id):
            return project_iterations.native_usage(run_id,BENCH_DATA/'missing-native'/run_id,_usage_input_tokens)
        return cluster_runner.stats(run_id)
    base = account_runtime.run_session_path(run_id) if account_runtime else (
        WORKSPACES_DIR / run_id / ".claude-home" / "projects"
    )
    if project_iterations and project_iterations.run_context(run_id):
        return project_iterations.native_usage(run_id, base, _usage_input_tokens)
    return native_session_usage(base)


# ============== 调度器：每账号 Semaphore(2) ==============
class Scheduler:
    def __init__(self, runner: Runner) -> None:
        self.runner = runner
        self._sems: dict[int, threading.Semaphore] = {}
        self._sems_lock = threading.Lock()
        self._batch_threads: dict[int, threading.Thread] = {}
        self._batch_restart: set[int] = set()
        self._batch_lock = threading.Lock()
        self._executing: set[tuple[str, int]] = set()
        self._execution_lock = threading.Lock()
        self._window_stop = threading.Event()

    def stop_window_waits(self) -> None:
        """关闭本进程时间等待，持久排队记录留待重启恢复。@return None。"""
        self._window_stop.set()

    def _wait_run_window(self, run_id: str, account: dict, attempt: int) -> Optional[dict]:
        """在不占执行资源时等待窗口，每次重读取消、身份和父任务事实。"""
        while not self._window_stop.is_set():
            run = self._get_run_state(run_id)
            if (not run or run["status"] != "queued" or run.get("deleted_at") is not None
                    or run.get("stop_requested_at") is not None or int(run["quota_attempt"]) != attempt):
                return None
            connection = get_db()
            try:
                current = _get_available_account(connection, account["id"])
                task = connection.execute("SELECT deleted_at FROM tasks WHERE id=?", (run["task_id"],)).fetchone()
                batch = connection.execute("SELECT status,deleted_at FROM task_batches WHERE id=?",
                    (run["batch_id"],)).fetchone() if run["batch_id"] else None
            finally:
                connection.close()
            if run["run_kind"] in PROJECT_RUN_KINDS:
                context = project_iterations.run_context(run_id) if project_iterations else None
                if not context or context["batch_status"] in ("stopping", "stopped", "blocked") or context["attempt_generation"] != context["batch_generation"]:
                    self._update_attempt(run_id, attempt, status="stopped", ended_at=time.time())
                    return None
                if not project_iterations.execution_allowed(run_id):
                    self._window_stop.wait(0.5)
                    continue
            if current is None:
                self._update_attempt(run_id, attempt, status="failed", error="账号不存在或已停用", ended_at=time.time())
                self._update_batch_item_for_run(run_id, "failed")
                return None
            account = dict(current)
            if (not task or task["deleted_at"] is not None or (batch and (batch["deleted_at"] is not None
                    or batch["status"] not in ("active", "quota_wait")))
                    or (run["run_kind"] == "warmup" and not account.get("warmup_enabled"))):
                self._update_attempt(run_id, attempt, status="stopped", ended_at=time.time())
                self._update_batch_item_for_run(run_id, "stopped")
                return None
            if quota_guard and quota_guard._cancel_changed_identity(run, account):
                return None
            policy = _account_run_window(account)
            if policy["allowed"]:
                return account
            fields = {"window_wait_until": policy.get("next_open_at") or 0}
            if not run.get("quota_identity"):
                fields["quota_identity"] = _quota_identity(account)
            if not self._update_attempt(run_id, attempt, **fields):
                return None
            self._window_stop.wait(min(15, max(0.05, (policy.get("next_open_at") or time.time() + 15) - time.time())))
        return None

    def _wait_batch_window(self, batch_id: int, account: dict) -> Optional[dict]:
        """等待批次可投放窗口，保留原随机间隔和人工暂停状态。"""
        while not self._window_stop.is_set():
            if self._get_batch_status(batch_id) != "active":
                return None
            connection = get_db()
            try:
                current = _get_available_account(connection, account["id"])
            finally:
                connection.close()
            if current is None:
                self._pause_batch_for_unavailable_account(batch_id)
                return None
            account = dict(current)
            policy = _account_run_window(account)
            with _db_lock:
                connection = get_db()
                try:
                    with connection:
                        connection.execute("UPDATE task_batches SET window_wait_until=? WHERE id=? AND status='active'",
                            (None if policy["allowed"] else policy.get("next_open_at") or 0, batch_id))
                finally:
                    connection.close()
            if policy["allowed"]:
                return account
            self._window_stop.wait(min(15, max(0.05, (policy.get("next_open_at") or time.time() + 15) - time.time())))
        return None

    def recover_window_waits(self) -> None:
        """恢复明确未启动的窗口排队，原停止意图只收口而不复活。

        :return: None；复用原 run、attempt 和冻结执行计划。
        """
        connection = get_db()
        try:
            rows = [dict(row) for row in connection.execute("SELECT r.*,t.prompt,t.timeout_sec FROM runs r "
                "JOIN tasks t ON t.id=r.task_id WHERE r.window_wait_until IS NOT NULL AND r.deleted_at IS NULL "
                "AND t.deleted_at IS NULL AND r.status IN ('queued','stopping')")]
        finally:
            connection.close()
        for run in rows:
            if PROJECTS_AGENT_ENABLED and run['run_kind'] in PROJECT_RUN_KINDS:
                continue
            if run.get("stop_requested_at") is not None or run["status"] == "stopping":
                self._update_attempt(run["id"], int(run["quota_attempt"]), status="stopped", ended_at=time.time())
                self._update_batch_item_for_run(run["id"], "stopped")
                continue
            if run.get("started_at") is not None or run.get("worker_container"):
                continue
            connection = get_db()
            try:
                row = connection.execute("SELECT * FROM accounts WHERE id=?", (run["account_id"],)).fetchone()
            finally:
                connection.close()
            if row is None or not _account_is_available(dict(row)):
                self._update_attempt(run["id"], int(run["quota_attempt"]), status="failed", error="账号不存在或已停用", ended_at=time.time())
                self._update_batch_item_for_run(run["id"], "failed")
                continue
            account = dict(row)
            task = {"id": run["task_id"], "prompt": run["prompt"], "timeout_sec": run["timeout_sec"],
                "claude_code_version": run["claude_code_version"], "claude_effort_level": run["claude_effort_level"],
                "quota_attempt": run["quota_attempt"], "model_override": (run["execution_model"]
                    if run["execution_model"] is not None else run["capture_model_override"]),
                "followup_plan_json": run["followup_plan_json"], "followup_timing_json": run["followup_timing_json"],
                "capture_full_http": run["run_kind"] == "capture", "capture_mode": run["capture_mode"],
                "capture_permission_mode": run["capture_permission_mode"]}
            self.submit(run["id"], account, task)

    def is_executing(self, run_id: str, attempt: int) -> bool:
        """
        查询代次是否仍在收口。

        :param run_id: 原 run ID
        :param attempt: 执行代次
        :return: 仍在执行或收口时返回 True
        """
        with self._execution_lock:
            return (run_id, attempt) in self._executing

    def _sem(self, account_id: int) -> threading.Semaphore:
        with self._sems_lock:
            if account_id not in self._sems:
                self._sems[account_id] = threading.Semaphore(PER_ACCOUNT_CONCURRENCY)
            return self._sems[account_id]

    def submit(self, run_id: str, account: dict, task: dict) -> None:
        threading.Thread(
            target=self._execute,
            args=(run_id, dict(account), dict(task)),
            daemon=True,
        ).start()

    def submit_batch(self, batch_id: int) -> None:
        """
        后台启动一个批次调度线程。

        :param batch_id: task_batches.id
        :return: None
        """
        with self._batch_lock:
            t = self._batch_threads.get(batch_id)
            if t and t.is_alive():
                self._batch_restart.add(batch_id)
                return
            t = threading.Thread(target=self._execute_batch, args=(batch_id,), daemon=True)
            self._batch_threads[batch_id] = t
            t.start()

    def recover_active_batches(self) -> None:
        """恢复 v3 服务重启前仍启用的活动批次，不恢复暂停或已结束批次。

        :return: None；原 item 状态和计划投放时间保持
        """
        connection = get_db()
        try:
            batches = connection.execute(
                "SELECT b.id FROM task_batches b JOIN accounts a ON a.id=b.account_id "
                "WHERE b.status='active' AND b.deleted_at IS NULL AND a.enabled=1 AND a.deleted_at IS NULL",
            ).fetchall()
        finally:
            connection.close()
        for batch in batches:
            self.submit_batch(int(batch["id"]))

    def _execute_batch(self, batch_id: int) -> None:
        try:
            conn = get_db()
            try:
                batch_row = conn.execute(
                    "SELECT * FROM task_batches WHERE id=? AND deleted_at IS NULL",
                    (batch_id,),
                ).fetchone()
                if not batch_row:
                    return
                account_row = conn.execute(
                    "SELECT * FROM accounts WHERE id=? AND enabled=1 AND deleted_at IS NULL",
                    (batch_row["account_id"],),
                ).fetchone()
                if not account_row:
                    self._pause_batch_for_unavailable_account(batch_id)
                    return
                items = conn.execute(
                    "SELECT bi.*, t.no AS topic_no, t.title, t.description "
                    "FROM task_batch_items bi JOIN topics t ON bi.topic_id=t.id "
                    "WHERE bi.batch_id=? AND bi.status IN ('pending','paused') ORDER BY bi.id",
                    (batch_id,),
                ).fetchall()
                batch = dict(batch_row)
                account = dict(account_row)
            finally:
                conn.close()

            # 重启恢复不能跳过此前保存的投放间隔；仍由原状态检查处理暂停和停止。
            if V3_ENABLED and batch.get("next_launch_at") and batch["next_launch_at"] > time.time():
                if not self._sleep_batch_delay(batch_id, batch["next_launch_at"] - time.time()):
                    return
            connection = get_db()
            try:
                active_runs = [row["id"] for row in connection.execute("SELECT id FROM runs WHERE batch_id=? "
                    "AND deleted_at IS NULL AND status IN ('queued','running','stopping','quota_wait')", (batch_id,))]
            finally:
                connection.close()
            for idx, item_row in enumerate(items):
                current = self._get_batch_status(batch_id)
                if current != "active":
                    break
                account = self._wait_batch_window(batch_id, account)
                if account is None:
                    break
                if quota_guard:
                    quota_guard.consume(account)
                    if (
                        quota_guard.snapshot(account)["blocked"]
                        or quota_guard.policy_snapshot(account, "normal")["blocked"]
                    ):
                        self._wait_batch_quota(batch_id, account)
                        break
                # 先投满并发窗口；之后每次等一个 run 收口再按随机间隔投放下一项。
                if len(active_runs) >= int(batch.get("concurrency") or 2):
                    self._wait_any_run_finished(active_runs)
                    if self._get_batch_status(batch_id) != "active":
                        break
                if idx >= int(batch.get("concurrency") or 2):
                    delay = self._random_batch_delay(batch)
                    if delay > 0:
                        self._set_batch_next_launch(batch_id, time.time() + delay)
                        if not self._sleep_batch_delay(batch_id, delay):
                            break
                account = self._wait_batch_window(batch_id, account)
                if account is None:
                    break
                item = dict(item_row)
                run_id = uuid.uuid4().hex[:12]
                created = self._create_batch_task_and_run(batch, account, item, run_id)
                if created is None:
                    if self._get_batch_status(batch_id) != "active":
                        break
                    continue
                task_id, claude_code_version, claude_effort_level = created
                task = {
                    "id": task_id,
                    "prompt": item["prompt"],
                    "timeout_sec": batch["timeout_sec"],
                    "batch_id": batch_id,
                    "topic_id": item["topic_id"],
                    "claude_code_version": claude_code_version,
                    "claude_effort_level": claude_effort_level,
                }
                self.submit(run_id, account, task)
                active_runs.append(run_id)

            self._wait_all_runs_finished(active_runs)
            self._finish_batch_when_done(batch_id)
        finally:
            with self._batch_lock:
                if self._batch_threads.get(batch_id) is threading.current_thread():
                    self._batch_threads.pop(batch_id, None)
                    should_restart = batch_id in self._batch_restart
                    self._batch_restart.discard(batch_id)
                    if should_restart and self._get_batch_status(batch_id) == "active":
                        t = threading.Thread(target=self._execute_batch, args=(batch_id,), daemon=True)
                        self._batch_threads[batch_id] = t
                        t.start()

    @scheduled_activity
    def _create_batch_task_and_run(
        self, batch: dict, account: dict, item: dict, run_id: str
    ) -> Optional[tuple[int, str, str]]:
        """
        为批次 item 创建兼容旧 runs 的 task + run。

        :param batch: task_batches 行
        :param account: accounts 行
        :param item: task_batch_items 行
        :param run_id: 新 run id
        :return: `(task_id, claude_code_version, claude_effort_level)`；批次不可执行时返回 None
        """
        claude_effort_level = effective_runtime_effort()
        candidates = item.get("followup_candidates_json")
        plan = encode_followups(sample_followups(decode_followups(candidates)))
        timing = sample_followup_timing(decode_followups(plan), batch["timeout_sec"], TIMEOUT_WRAPUP_SEC)
        with _db_lock:
            conn = get_db()
            try:
                with conn:
                    current_batch = conn.execute(
                        "SELECT status FROM task_batches WHERE id=? AND deleted_at IS NULL",
                        (batch["id"],),
                    ).fetchone()
                    current_item = conn.execute(
                        "SELECT status FROM task_batch_items WHERE id=?",
                        (item["id"],),
                    ).fetchone()
                    current_account = _get_available_account(conn, int(account["id"]))
                    if (
                        not current_batch
                        or current_batch["status"] != "active"
                        or not current_item
                        or current_item["status"] not in ("pending", "paused")
                    ):
                        return None
                    if not current_account:
                        conn.execute(
                            "UPDATE task_batches SET status='paused', next_launch_at=NULL, "
                            "updated_at=julianday('now') WHERE id=? AND status='active'",
                            (batch["id"],),
                        )
                        return None
                    claude_code_version, version_source = _resolve_account_cli_version(dict(current_account))
                    cur = conn.execute(
                        "INSERT INTO tasks(topic_no, title, prompt, account_id, batch_id, "
                        "topic_id, timeout_sec, repeat_n, followup_candidates_json) VALUES(?,?,?,?,?,?,?,?,?)",
                        (
                            item["topic_no"],
                            item["title"],
                            item["prompt"],
                            account["id"],
                            batch["id"],
                            item["topic_id"],
                            batch["timeout_sec"],
                            1,
                            candidates or "[]",
                        ),
                    )
                    task_id = int(cur.lastrowid)
                    conn.execute(
                        "INSERT INTO runs(id, task_id, account_id, batch_id, topic_id, status, "
                        "claude_code_version, claude_code_version_source, claude_effort_level, followup_plan_json, followup_timing_json) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            run_id,
                            task_id,
                            account["id"],
                            batch["id"],
                            item["topic_id"],
                            "queued",
                            claude_code_version,
                            version_source,
                            claude_effort_level,
                            plan,
                            timing,
                        ),
                    )
                    conn.execute(
                        "UPDATE task_batch_items SET task_id=?, run_id=?, status='queued', "
                        "updated_at=julianday('now') WHERE id=?",
                        (task_id, run_id, item["id"]),
                    )
                    return task_id, claude_code_version, claude_effort_level
            finally:
                conn.close()



    def _pause_batch_for_unavailable_account(self, batch_id: int) -> None:
        """
        账号被删除或停用后暂停批次，避免后台继续投放新 run。

        :param batch_id: task_batches.id
        :return: None
        """
        with _db_lock:
            conn = get_db()
            try:
                with conn:
                    conn.execute(
                        "UPDATE task_batches SET status='paused', next_launch_at=NULL, "
                        "updated_at=julianday('now') WHERE id=? AND status='active'",
                        (batch_id,),
                    )
            finally:
                conn.close()

    def _get_batch_status(self, batch_id: int) -> str:
        conn = get_db()
        try:
            row = conn.execute(
                "SELECT status FROM task_batches WHERE id=?",
                (batch_id,),
            ).fetchone()
            return row["status"] if row else "deleted"
        finally:
            conn.close()

    def _random_batch_delay(self, batch: dict) -> int:
        low = max(0, int(batch.get("interval_min_sec") or 0))
        high = max(0, int(batch.get("interval_max_sec") or 0))
        if high < low:
            high = low
        if high <= 0:
            return 0
        return random.randint(low, high)

    def _set_batch_next_launch(self, batch_id: int, next_launch_at: float) -> None:
        with _db_lock:
            conn = get_db()
            try:
                with conn:
                    conn.execute(
                        "UPDATE task_batches SET next_launch_at=?, updated_at=julianday('now') WHERE id=?",
                        (next_launch_at, batch_id),
                    )
            finally:
                conn.close()

    def _sleep_batch_delay(self, batch_id: int, delay: int) -> bool:
        """
        按秒等待批次间隔，让暂停操作不必等完整随机间隔结束才生效。

        :param batch_id: task_batches.id
        :param delay: 需要等待的秒数
        :return: 等待结束后批次仍为 active 时返回 True
        """
        deadline = time.time() + max(0, delay)
        while time.time() < deadline:
            if self._get_batch_status(batch_id) != "active":
                return False
            time.sleep(min(1, max(0, deadline - time.time())))
        return self._get_batch_status(batch_id) == "active"

    def _finish_batch_when_done(self, batch_id: int) -> None:
        with _db_lock:
            conn = get_db()
            try:
                with conn:
                    row = conn.execute(
                        "SELECT COUNT(*) AS n FROM task_batch_items "
                        "WHERE batch_id=? AND status IN ('pending','paused','queued','running','quota_wait')",
                        (batch_id,),
                    ).fetchone()
                    status = "done" if row and row["n"] == 0 else "active"
                    conn.execute(
                        "UPDATE task_batches SET status=?, next_launch_at=NULL, "
                        "updated_at=julianday('now') WHERE id=? AND status='active'",
                        (status, batch_id),
                    )
            finally:
                conn.close()

    def _wait_any_run_finished(self, run_ids: list[str]) -> None:
        """
        等待活跃 run 列表里至少一个结束，并原地移除已结束项。

        :param run_ids: 活跃 run id 列表
        :return: None
        """
        while run_ids:
            statuses = self._get_run_statuses(run_ids)
            if any(status == "quota_wait" for status in statuses.values()):
                # 其它已在途执行由各自线程收口；批次等待不能占住一个永久等终态的调度线程。
                run_ids.clear()
                return
            done = [rid for rid in run_ids if statuses.get(rid) in _TERMINAL_RUN_STATUSES or statuses.get(rid) == "quota_wait"]
            if done:
                for rid in done:
                    run_ids.remove(rid)
                return
            time.sleep(2)

    def _wait_all_runs_finished(self, run_ids: list[str]) -> None:
        """
        等待批次投放出的所有 run 结束。

        :param run_ids: run id 列表
        :return: None
        """
        while run_ids:
            self._wait_any_run_finished(run_ids)

    def _get_run_statuses(self, run_ids: list[str]) -> dict[str, str]:
        if not run_ids:
            return {}
        placeholders = ",".join("?" for _ in run_ids)
        conn = get_db()
        try:
            rows = conn.execute(
                f"SELECT id, status FROM runs WHERE id IN ({placeholders})",
                run_ids,
            ).fetchall()
            return {r["id"]: r["status"] for r in rows}
        finally:
            conn.close()

    @scheduled_activity
    def _execute(self, run_id: str, account: dict, task: dict) -> None:
        attempt = int(task.get("quota_attempt") or 0)
        with self._execution_lock:
            if (run_id, attempt) in self._executing:
                return
            self._executing.add((run_id, attempt))
        sem = self._sem(account["id"])
        sem_acquired = False
        deferred_for_window = False
        sid: Optional[str] = None
        wid: Optional[str] = None
        managed_refresh_stop = threading.Event()
        managed_refresh_thread: Optional[threading.Thread] = None
        attempt = int(task.get("quota_attempt") or 0)
        source = _quota_source(run_id, attempt)
        try:
            flows_path = FLOWS_DIR / account["name"] / str(task["id"]) / run_id
            capture_full_http = bool(task.get("capture_full_http"))
            initial_state = self._get_run_state(run_id)
            if initial_state and initial_state.get('run_kind') == 'project_review' and account_runtime:
                flows_path = account_runtime.reviews.root_for_run(run_id) / 'flows'
            task = dict(task, followup_plan_json=(initial_state or {}).get("followup_plan_json"),
                followup_timing_json=(initial_state or {}).get("followup_timing_json"))
            if not initial_state or initial_state.get("deleted_at") is not None:
                return
            if int(initial_state.get("quota_attempt") or 0) != attempt:
                return
            if initial_state["status"] in ("stopping", "stopped"):
                self._update_batch_item_for_run(run_id, "stopped")
                return
            ready_account = self._wait_run_window(run_id, account, attempt)
            if ready_account is None:
                return
            account = ready_account
            if quota_guard and _execution_workload(initial_state.get("run_kind")) is not None:
                quota_guard.consume(account)
                if quota_guard.policy_snapshot(account, _execution_workload(initial_state["run_kind"]), source)["blocked"]:
                    if not initial_state.get("quota_identity"):
                        self._update_attempt(
                            run_id,
                            attempt,
                            quota_identity=_quota_identity(account),
                        )
                    self._mark_quota_wait(run_id, account, attempt)
                    return
            sem.acquire()
            sem_acquired = True
            with _oauth_owner_lock(str(account["name"])):
                conn = get_db()
                try:
                    current_account_row = _get_available_account(conn, int(account["id"]))
                    if not current_account_row:
                        self._update_attempt(
                            run_id, attempt,
                            status="failed",
                            error="账号不存在或已停用",
                            ended_at=time.time(),
                        )
                        self._update_batch_item_for_run(run_id, "failed")
                        return
                    account = dict(current_account_row)
                finally:
                    conn.close()
                current = self._get_run_state(run_id)
                if (not current or current["status"] != "queued" or current.get("stop_requested_at")
                        or int(current.get("quota_attempt") or 0) != attempt):
                    return
                task['claude_code_version'] = _ensure_run_claude_code_version(current)
                if quota_guard and quota_guard._cancel_changed_identity(current, account):
                    return
                if quota_guard and not current.get("quota_identity"):
                    self._update_attempt(run_id, attempt, quota_identity=_quota_identity(account))
                if login_manager and login_manager.has_active_name(str(account["name"])):
                    if self._update_attempt(run_id, attempt, status="failed", error="账号正在重新授权，请完成后再次运行", ended_at=time.time()):
                        self._update_batch_item_for_run(run_id, "failed")
                    return
                conn = get_db()
                try:
                    parent_task = conn.execute("SELECT deleted_at FROM tasks WHERE id=?", (task["id"],)).fetchone()
                    parent_batch = conn.execute("SELECT status,deleted_at FROM task_batches WHERE id=?", (current["batch_id"],)).fetchone() if current["batch_id"] else None
                finally:
                    conn.close()
                if (not parent_task or parent_task["deleted_at"] is not None
                        or (parent_batch and (parent_batch["deleted_at"] is not None or parent_batch["status"] not in ("active", "quota_wait")))
                        or (current["run_kind"] == "warmup" and not account.get("warmup_enabled"))):
                    if self._update_attempt(run_id, attempt, status="stopped", ended_at=time.time()):
                        self._update_batch_item_for_run(run_id, "stopped")
                    return
                policy = _account_run_window(account)
                if not policy["allowed"] or (current["run_kind"] in PROJECT_RUN_KINDS and
                        (not project_iterations or not project_iterations.execution_allowed(run_id))):
                    self._update_attempt(run_id, attempt, window_wait_until=(policy.get("next_open_at") or 0) if not policy["allowed"] else None)
                    deferred_for_window = True
                    return
                # 首次进入启动流程即固化模型；自动恢复读取原 run 的快照。
                model = current.get("execution_model")
                if model is None:
                    model = (task.get("model_override") or "") if capture_full_http else effective_runtime_model()
                    self._update_attempt(run_id, attempt, execution_model=model)
                task["model_override"] = model
                task["warmup"] = current.get("run_kind") == "warmup"
                workload = (
                    _execution_workload(current["run_kind"])
                )
                if quota_guard and not quota_guard.admit(
                    account,
                    source,
                    workload=workload,
                ):
                    state = quota_guard.snapshot(account)
                    if state.get("account_error"):
                        self._update_attempt(run_id, attempt, status="auth_failed", error=state["message"], ended_at=time.time())
                        self._update_batch_item_for_run(run_id, "auth_failed")
                    else:
                        self._mark_quota_wait(run_id, account, attempt)
                    return
                if attempt > 0:
                    task["resume_session_id"] = _find_latest_claude_session_id(run_id)
                if account.get("cc2api_account_id") is not None:
                    timeout_sec = max(60, int(task.get("timeout_sec") or 1800))
                    try:
                        _sync_bound_account_credentials_locked(account, timeout_sec + 600)
                    except Exception as exc:
                        error = _redact_cc2api_error(exc)
                        if quota_guard and "invalid_grant" in error:
                            quota_guard.record_auth_failure(account, "invalid_grant")
                        self._update_attempt(
                            run_id, attempt,
                            status="failed",
                            error=error,
                            ended_at=time.time(),
                        )
                        self._update_batch_item_for_run(run_id, "failed")
                        if warmup_scheduler:
                            warmup_scheduler.handle_run_sync_failure(run_id, account, exc)
                        return
                # 同步凭据可能跨过边界，此时尚未发起执行，仍应回到原队列等待。
                policy = _account_run_window(account)
                if not policy["allowed"] or (current["run_kind"] in PROJECT_RUN_KINDS and
                        (not project_iterations or not project_iterations.execution_allowed(run_id))):
                    self._update_attempt(run_id, attempt, window_wait_until=(policy.get("next_open_at") or 0) if not policy["allowed"] else None)
                    deferred_for_window = True
                    return
                if not self._update_attempt(
                    run_id,
                    attempt,
                    status="running",
                    window_wait_until=None,
                    started_at=time.time(),
                    workspace_dir=str(WORKSPACES_DIR / run_id),
                    flows_dir=str(flows_path),
                    capture_summary_path=str(flows_path / "capture_index.json") if capture_full_http else None,
                ):
                    return
                if warmup_scheduler:
                    warmup_scheduler.handle_run_started(run_id)
                try:
                    sid, wid = self.runner.start_run(run_id, account, task)
                except Exception as exc:
                    if V3_ENABLED and isinstance(exc, RuntimeBusy) and not task.get("warmup"):
                        state = quota_guard.snapshot(account) if quota_guard else {}
                        policy = quota_guard.policy_snapshot(account, "normal", source) if quota_guard else {}
                        if state.get("blocked") or policy.get("blocked"):
                            quota_guard.release(account, source, unstarted=True)
                            self._mark_quota_wait(run_id, account, attempt)
                        else:
                            self._update_attempt(run_id, attempt, status="queued", started_at=None, ended_at=None,
                                worker_container=None, sidecar_container=None, error=str(exc))
                            deferred_for_window = True
                        return
                    deferred = bool(task.get("warmup") and isinstance(exc, RuntimeBusy))
                    self._update_attempt(
                        run_id, attempt,
                        status="stopped" if deferred else "failed",
                        error="养号顺延：" + str(exc) if deferred else str(exc),
                        ended_at=time.time(),
                    )
                    self._update_batch_item_for_run(run_id, "failed")
                    return
                self._update_attempt(run_id, attempt, sidecar_container=sid, worker_container=wid)
            try:
                if account.get("cc2api_account_id") is not None or current.get('run_kind') == 'project_review':
                    managed_refresh_thread = threading.Thread(
                        target=self.runner.watch_managed_oauth_refresh,
                        args=(run_id, account, managed_refresh_stop, wid),
                        daemon=True,
                    )
                    managed_refresh_thread.start()
                run_state = self._get_run_state(run_id)
                if run_state and run_state["status"] in ("stopping", "stopped"):
                    self.runner.persist_worker_profile(wid)
                    self.runner.cleanup(sid, wid)
                    self._update_attempt(run_id, attempt, status="stopped", ended_at=time.time())
                    self._update_batch_item_for_run(run_id, "stopped")
                    return
                exit_code = self.runner.wait_worker(wid)
                if quota_guard:
                    # 先消费最后的本地观察，再发布终态，让批次看到本次执行产生的额度。
                    quota_guard.consume(account)
                run_state = self._get_run_state(run_id)
                if (run_state and run_state["status"] in _TERMINAL_RUN_STATUSES
                        and run_state.get("stop_requested_at") is not None):
                    # 兼容已持久化的停止终态，只补实际退出码，保留原原因和结束时刻。
                    with _db_lock:
                        connection = get_db()
                        try:
                            with connection:
                                connection.execute("UPDATE runs SET exit_code=? WHERE id=? AND quota_attempt=? "
                                    "AND status=? AND stop_requested_at IS NOT NULL",
                                    (exit_code, run_id, attempt, run_state["status"]))
                        finally:
                            connection.close()
                    return
                if run_state and run_state["status"] in ("stopping", "stopped"):
                    status = "stopped"
                elif exit_code == 0:
                    status = "success"
                elif exit_code == 124:
                    status = "timeout"
                elif exit_code == 42:
                    status = "auth_failed"
                else:
                    status = "failed"
                worker_status = self.runner.read_worker_status(run_id)
                error = worker_status.get("error") if isinstance(worker_status.get("error"), str) else None
                status_hint = worker_status.get("status")
                if status != "stopped" and (exit_code == 43 or status_hint == "quota_wait"):
                    if quota_guard:
                        quota_guard.record_control_state(account, source, worker_status)
                    if quota_guard and error and error.startswith("被动识别额度耗尽:"):
                        quota_guard.record_worker_limit(account, error.split(":", 1)[1])
                    self._mark_quota_wait(run_id, account, attempt)
                    return
                if status_hint == "auth_failed" and status != "stopped":
                    status = "auth_failed"
                    error = error or "OAuth 认证失败"
                    if quota_guard and ("account_on_hold" in error or "invalid_grant" in error):
                        quota_guard.record_auth_failure(account, "account_on_hold" if "account_on_hold" in error else "invalid_grant")
                elif status_hint in ("failed", "timeout") and status != "stopped":
                    status = status_hint
                update_fields = {
                    "status": status,
                    "exit_code": exit_code,
                    "ended_at": time.time(),
                }
                if error and status not in ("success", "stopped"):
                    update_fields["error"] = error
                if self._update_attempt(run_id, attempt, **update_fields):
                    self._update_batch_item_for_run(run_id, status)
            except Exception as e:
                run_state = self._get_run_state(run_id)
                status = "stopped" if run_state and run_state["status"] in ("stopping", "stopped") else "failed"
                self._update_attempt(run_id, attempt, status=status, error=str(e), ended_at=time.time())
                self._update_batch_item_for_run(run_id, status)
            finally:
                managed_refresh_stop.set()
                if managed_refresh_thread and managed_refresh_thread.is_alive():
                    managed_refresh_thread.join(timeout=2)
                self.runner.persist_worker_profile(wid)
                self.runner.cleanup(sid, wid)
                if wid and quota_guard:
                    quota_guard.consume(account)
                # 节点停止回执已经冻结本次产物；本机路径继续沿原额度归档合同。
                if (self._get_run_state(run_id) or {}).get("status") == "quota_wait" and not (
                        cluster_runner and cluster_runner.for_run(run_id) is not None):
                    archive = (account_runtime.run_artifact_path(run_id, "status.json").parent / "quota"
                        if account_runtime else WORKSPACES_DIR / run_id / ".quota") / f"attempt-{attempt}"
                    archive.mkdir(parents=True, exist_ok=True)
                    names = (("status.json", "status.json"), ("transcript.log", "transcript.log")) if account_runtime else (
                        (".bench-status.json", ".bench-status.json"), (".bench-transcript.log", ".bench-transcript.log"))
                    for source_name, target_name in names:
                        path = account_runtime.run_artifact_path(run_id, source_name) if account_runtime else WORKSPACES_DIR / run_id / source_name
                        if path.exists():
                            shutil.copy2(path, archive / target_name)
        finally:
            try:
                if quota_guard:
                    quota_guard.release(account, source, unstarted=deferred_for_window)
                if warmup_scheduler:
                    warmup_scheduler.handle_run_terminal(run_id, account.get("cc2api_account_id"))
            finally:
                if sem_acquired:
                    sem.release()
                with self._execution_lock:
                    self._executing.discard((run_id, attempt))
                current_project_run = self._get_run_state(run_id)
                if (project_iterations and current_project_run and current_project_run["run_kind"] in PROJECT_RUN_KINDS
                        and current_project_run["status"] in _TERMINAL_RUN_STATUSES | {"quota_wait"}):
                    cleanup_error = None
                    try:
                        self.runner.cleanup_quota_run(run_id)
                        if account_runtime and project_iterations.run_context(run_id).get("workspace_relative"):
                            remote = cluster_runner.for_run(run_id) if cluster_runner else None
                            directory = (BENCH_DATA/'missing-run-session'/run_id if remote is not None
                                else account_runtime.run_session_path(run_id))
                            project_iterations.record_native_end(run_id,directory)
                    except Exception as error:
                        cleanup_error = "原执行未能严格收口：" + type(error).__name__
                    project_iterations.execution_released(run_id, attempt, cleanup_error)
                if deferred_for_window and not self._window_stop.is_set():
                    # 先释放账号资源和本代去重标记，再由同一执行进入时间等待。
                    if not self._window_stop.wait(0.5):
                        self.submit(run_id, account, task)

    def _wait_batch_quota(self, batch_id: int, account: dict) -> None:
        state = quota_guard.snapshot(account)
        if not state.get("blocked"):
            policy = quota_guard.policy_snapshot(account, "normal", quota_state=state)
            if policy["blocked"]:
                state = {**state, **{
                    "resume_at": policy["resume_at"],
                    "message": policy["message"],
                }}
        with _db_lock:
            conn = get_db()
            try:
                with conn:
                    if account_runtime:
                        conn.execute("UPDATE task_batches SET status='quota_wait' "
                                     "WHERE id=? AND status='active'", (batch_id,))
                    else:
                        conn.execute("UPDATE task_batches SET status='quota_wait',next_launch_at=? "
                                     "WHERE id=? AND status='active'", (state["resume_at"], batch_id))
            finally:
                conn.close()

    def _update_attempt(self, run_id: str, attempt: int, **fields) -> bool:
        if not fields:
            return False
        cols = ", ".join(f"{key}=?" for key in fields)
        with _db_lock:
            conn = get_db()
            try:
                with conn:
                    cur = conn.execute(f"UPDATE runs SET {cols} WHERE id=? AND quota_attempt=? "
                                       "AND status IN ('queued','running','stopping') AND deleted_at IS NULL "
                                       "AND (stop_requested_at IS NULL OR ?='stopped')",
                                       [*fields.values(), run_id, attempt, fields.get("status")])
                    return cur.rowcount == 1
            finally:
                conn.close()

    def _mark_quota_wait(self, run_id: str, account: dict, attempt: int) -> None:
        state = quota_guard.snapshot(account) if quota_guard else {}
        if state.get("account_error"):
            if self._update_attempt(run_id, attempt, status="auth_failed", error=state["message"], ended_at=time.time()):
                self._update_batch_item_for_run(run_id, "auth_failed")
            return
        resume_at = state.get("resume_at")
        current = self._get_run_state(run_id) or {}
        if quota_guard and not state.get("blocked"):
            workload = _execution_workload(current.get("run_kind"))
            if workload in ("normal", "warmup"):
                policy = quota_guard.policy_snapshot(account, workload)
                if policy["enabled"] and (
                    workload == "warmup" or policy["blocked"]
                ):
                    fallback = "等待原养号会话恢复" if workload == "warmup" else "等待任务额度更新"
                    state = {
                        **state,
                        "message": policy["message"] or fallback,
                        "resume_at": policy["resume_at"],
                    }
                resume_at = state["resume_at"]
        if current.get("run_kind") == "capture" and resume_at is not None:
            resume_at = max(resume_at, time.time() + 900)
        if not self._update_attempt(run_id, attempt, status="quota_wait", ended_at=None,
                                    quota_identity=current.get("quota_identity") or _quota_identity(account),
                                    quota_resume_at=resume_at, error=state.get("message") or "额度耗尽，等待可信恢复时间"):
            return
        self._update_batch_item_for_run(run_id, "quota_wait")
        with _db_lock:
            conn = get_db()
            try:
                with conn:
                    conn.execute("UPDATE task_batches SET status='quota_wait',next_launch_at=?,updated_at=julianday('now') "
                                 "WHERE id=(SELECT batch_id FROM runs WHERE id=?) AND status='active'", (resume_at, run_id))
                    conn.execute("UPDATE accounts SET warmup_last_status='quota_wait',warmup_next_run_at=?,warmup_last_error=? "
                                 "WHERE id=? AND warmup_enabled=1 AND warmup_last_run_id=?",
                                 (resume_at, state.get("message"), account["id"], run_id))
            finally:
                conn.close()

    def _update(self, run_id: str, **fields) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        params = list(fields.values()) + [run_id]
        with _db_lock:
            conn = get_db()
            try:
                with conn:
                    conn.execute(f"UPDATE runs SET {cols} WHERE id=?", params)
            finally:
                conn.close()

    def _get_run_state(self, run_id: str) -> Optional[dict]:
        conn = get_db()
        try:
            row = conn.execute(
                "SELECT * FROM runs WHERE id=?",
                (run_id,),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def _update_batch_item_for_run(self, run_id: str, status: str) -> None:
        with _db_lock:
            conn = get_db()
            try:
                with conn:
                    if status == "stopped":
                        conn.execute(
                            "UPDATE task_batch_items SET status=?, updated_at=julianday('now') "
                            "WHERE run_id=? AND status!='paused'",
                            (status, run_id),
                        )
                        return
                    conn.execute(
                        "UPDATE task_batch_items SET status=?, updated_at=julianday('now') "
                        "WHERE run_id=?",
                        (status, run_id),
                    )
            finally:
                conn.close()


class WarmupScheduler:
    """兼容账号养号入口，v3 委托独立工程引擎，旧环境保留 worker 调度。"""

    def __init__(self, scheduler: Scheduler) -> None:
        """
        初始化养号调度器。

        :param scheduler: 现有真实 run 调度器
        :return: None
        """
        self.scheduler = scheduler
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        """
        仅在旧环境恢复养号并启动扫描，v3 使用工程引擎自己的计划。

        :return: None
        """
        if V3_ENABLED or isinstance(warmup_pi_service, ProjectsService):
            return
        if self._thread and self._thread.is_alive():
            return
        self._recover_stale_runs()
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """
        请求养号后台线程停止。

        :return: None
        """
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3)

    def trigger_account(self, account_id: int, require_due: bool = False) -> dict:
        """
        v3 委托独立工程空间，旧环境才创建题库 task/run。

        :param account_id: bench accounts.id
        :param require_due: 是否要求 `warmup_next_run_at` 已到期
        :return: 是否启动、真实工程 work_id，或旧环境 run_id。
        """
        if isinstance(warmup_pi_service, ProjectsService):
            view = warmup_pi_service.start(account_id, scheduled=require_due)
            agent = next((item for item in view['agents'] if item['account_id'] == account_id), None)
            return {'started': bool(agent and agent['controller_active']), 'engine': 'projects',
                'work_id': (agent.get('work') or {}).get('id') if agent else None,
                'status': agent.get('status') if agent else None, 'message': agent.get('message') if agent else None}
        if V3_ENABLED:
            raise ValueError('工程养号服务尚未就绪，不会回退到题库执行')
        connection = get_db()
        try:
            row = _get_available_account(connection, account_id)
        finally:
            connection.close()
        if row:
            policy = _account_run_window(dict(row))
            if not policy["allowed"]:
                return {"started": False, "run_id": None, "run_window": policy}
        if account_runtime:
            connection = get_db()
            try:
                row = _get_available_account(connection, account_id)
                candidate = dict(row) if row else None
                formal = connection.execute("SELECT 1 FROM runs WHERE account_id=? AND run_kind!='warmup' "
                    "AND status IN ('queued','running','stopping','quota_wait') LIMIT 1", (account_id,)).fetchone()
            finally:
                connection.close()
            with account_runtime.lock:
                busy = bool(formal) or any(job["row"]["account_id"] == account_id for job in account_runtime.jobs.values())
            if candidate and candidate.get("cc2api_account_id") is not None and not busy:
                try:
                    snapshot = cc2api_client._request("GET", f"/admin/runtime/accounts/{candidate['cc2api_account_id']}/lease")
                    busy = bool(snapshot["lease"])
                except Exception:
                    busy = True
            if busy:
                connection = get_db()
                try:
                    with connection:
                        connection.execute("UPDATE accounts SET warmup_next_run_at=?,warmup_last_status='scheduled' "
                            "WHERE id=? AND warmup_enabled=1", (time.time() + 60, account_id))
                finally:
                    connection.close()
                return {"started": False, "run_id": None}
        if quota_guard:
            conn = get_db()
            try:
                row = _get_available_account(conn, account_id)
                candidate = dict(row) if row else None
                active = conn.execute("SELECT 1 FROM runs WHERE account_id=? AND run_kind='warmup' "
                                      "AND status IN ('queued','running','stopping','quota_wait') LIMIT 1", (account_id,)).fetchone()
            finally:
                conn.close()
            if active:
                return {"started": False, "run_id": None}
            if candidate and candidate.get("warmup_enabled") and (account_runtime or candidate.get("cc2api_account_id") is not None):
                quota_guard.consume(candidate)
                state = quota_guard.snapshot(candidate)
                warmup_state = quota_guard.warmup_snapshot(candidate)
                if not state["blocked"] and warmup_state["blocked"]:
                    state = {**state, "blocked": True, "resume_at": warmup_state["resume_at"],
                             "message": warmup_state["message"]}
                if state["blocked"] or state.get("recovery_source"):
                    with _db_lock:
                        conn = get_db()
                        try:
                            with conn:
                                conn.execute("UPDATE accounts SET warmup_last_status='quota_wait',warmup_next_run_at=?,warmup_last_error=? "
                                             "WHERE id=? AND warmup_enabled=1", (state["resume_at"], state["message"], account_id))
                        finally:
                            conn.close()
                    return {"started": False, "run_id": None}
        account = self._claim_account(account_id, require_due)
        if not account:
            return {"started": False, "run_id": None}
        try:
            if account.get("cc2api_account_id") is not None:
                _sync_bound_account_credentials(account, 2400)
        except Exception as exc:
            self._record_sync_failure(account, exc)
            return {"started": False, "run_id": None}

        topic = self._select_topic(account_id)
        if not topic:
            self._pause_account(
                account,
                "题库没有可用题目，养号已暂停",
            )
            return {"started": False, "run_id": None}

        conn = get_db()
        try:
            recent_fingerprints = _load_recent_topic_prompt_fingerprints(conn)
        finally:
            conn.close()
        prompt = build_topic_prompt(topic, "natural", recent_fingerprints)
        created = self._create_task_and_run(account, topic, prompt)
        if not created:
            return {"started": False, "run_id": None}
        run_id, task_id, claude_code_version, claude_effort_level = created
        task = {
            "id": task_id,
            "prompt": prompt,
            "timeout_sec": 1800,
            "topic_id": topic["id"],
            "claude_code_version": claude_code_version,
            "claude_effort_level": claude_effort_level,
        }
        self.scheduler.submit(run_id, account, task)
        return {"started": True, "run_id": run_id, "task_id": task_id}

    def handle_run_started(self, run_id: str) -> None:
        """
        把已进入真实执行链路的养号 run 同步到账号最近状态。

        :param run_id: runs.id
        :return: None
        """
        with _db_lock:
            conn = get_db()
            try:
                with conn:
                    run_row = conn.execute(
                        "SELECT account_id, run_kind, status FROM runs WHERE id=?",
                        (run_id,),
                    ).fetchone()
                    if (
                        not run_row
                        or run_row["run_kind"] != "warmup"
                        or run_row["status"] != "running"
                    ):
                        return
                    if _warmup_engine_taken_over(run_row['account_id'], connection=conn):
                        return
                    conn.execute(
                        "UPDATE accounts SET warmup_last_status='running' "
                        "WHERE id=? AND warmup_enabled=1 AND warmup_last_run_id=?",
                        (run_row["account_id"], run_id),
                    )
            finally:
                conn.close()

    def handle_run_sync_failure(
        self,
        run_id: str,
        account: dict,
        exc: Exception,
    ) -> None:
        """
        把养号 run 启动前的凭据同步失败写回账号调度状态。

        :param run_id: 同步失败的 runs.id
        :param account: worker 启动前锁内重读的 accounts 行
        :param exc: cc2api 同步异常
        :return: None
        """
        conn = get_db()
        try:
            run_row = conn.execute(
                "SELECT account_id, run_kind FROM runs WHERE id=?",
                (run_id,),
            ).fetchone()
        finally:
            conn.close()
        if (
            not run_row
            or run_row["run_kind"] != "warmup"
            or int(run_row["account_id"]) != int(account["id"])
        ):
            return
        self._record_sync_failure(account, exc)

    def handle_run_terminal(
        self,
        run_id: str,
        expected_cc2api_account_id: Optional[int] = None,
    ) -> None:
        """
        在养号 run 终态后更新失败计数并安排下一次随机触发。

        :param run_id: runs.id
        :param expected_cc2api_account_id: 本次 run 启动时绑定的 cc2api 账号 ID
        :return: None
        """
        conn = get_db()
        try:
            run_row = conn.execute(
                "SELECT id, account_id, run_kind, status, error FROM runs WHERE id=?",
                (run_id,),
            ).fetchone()
            if (
                not run_row
                or run_row["run_kind"] != "warmup"
                or run_row["status"] not in _TERMINAL_RUN_STATUSES
            ):
                return
            run = dict(run_row)
        finally:
            conn.close()

        with _db_lock:
            conn = get_db()
            try:
                with conn:
                    if _warmup_engine_taken_over(run['account_id'], connection=conn):
                        return
                    account_row = conn.execute(
                        "SELECT * FROM accounts WHERE id=?",
                        (run["account_id"],),
                    ).fetchone()
                    if not account_row:
                        return
                    account = dict(account_row)
                    if (
                        (not account_runtime and account.get("cc2api_account_id") is None)
                        or account.get("warmup_last_run_id") != run_id
                    ):
                        return
                    if (
                        expected_cc2api_account_id is not None
                        and account["cc2api_account_id"] != expected_cc2api_account_id
                    ):
                        # run 进入终态后可能立即发生改绑；旧 run 不能把认证结果写到新绑定上。
                        return
                    current_last_status = str(account.get("warmup_last_status") or "")
                    currently_enabled = int(account.get("warmup_enabled") or 0) == 1
                    if current_last_status == run["status"] and (
                        account.get("warmup_next_run_at") is not None
                        or not currently_enabled
                    ):
                        return
                    if not currently_enabled and current_last_status in ("off", "paused"):
                        return
                    if (
                        current_last_status == "sync_failed"
                        and account.get("warmup_next_run_at") is not None
                    ):
                        # 排队后同步失败已经按临时故障安排短重试，不能再被普通 failed 终态覆盖。
                        return

                    if (run.get("error") or "").startswith("养号顺延："):
                        conn.execute("UPDATE accounts SET warmup_last_status='scheduled',warmup_next_run_at=?,warmup_last_error=NULL WHERE id=? AND warmup_enabled=1",
                            (time.time() + 60, account["id"]))
                        return

                    auth_failures = int(account.get("warmup_auth_failures") or 0)
                    enabled = currently_enabled
                    error = _redact_cc2api_error(run.get("error")) if run.get("error") else None
                    permanent_auth_error = bool(
                        run["status"] == "auth_failed"
                        and error
                        and _cc2api_error_detail_is_permanent(error)
                    )
                    if permanent_auth_error:
                        auth_failures += 1
                        enabled = False
                        error = f"cc2api 凭据错误，养号已自动暂停：{error}"
                    elif run["status"] == "auth_failed":
                        auth_failures += 1
                        if auth_failures >= 3:
                            enabled = False
                            error = "连续 3 次养号认证失败，已自动暂停"
                    else:
                        auth_failures = 0
                    next_run_at = self._next_run_at(account) if enabled else None
                    last_status = run["status"] if enabled else "paused"
                    conn.execute(
                        "UPDATE accounts SET warmup_enabled=?, warmup_next_run_at=?, "
                        "warmup_last_status=?, warmup_last_error=?, warmup_auth_failures=? "
                        "WHERE id=? AND cc2api_account_id IS ?",
                        (
                            int(enabled),
                            next_run_at,
                            last_status,
                            error,
                            auth_failures,
                            account["id"],
                            account["cc2api_account_id"],
                        ),
                    )
            finally:
                conn.close()

    def _loop(self) -> None:
        while not self._stop.is_set():
            self._tick()
            self._stop.wait(max(1.0, WARMUP_SCHEDULER_TICK_SEC))

    def _tick(self) -> None:
        if V3_ENABLED or isinstance(warmup_pi_service, ProjectsService):
            return
        now = time.time()
        conn = get_db()
        try:
            rows = conn.execute(
                "SELECT id FROM accounts WHERE enabled=1 AND deleted_at IS NULL "
                "AND warmup_enabled=1 "
                "AND warmup_next_run_at IS NOT NULL AND warmup_next_run_at<=? ORDER BY id",
                (now,),
            ).fetchall()
            account_ids = [int(row["id"]) for row in rows]
        finally:
            conn.close()
        for account_id in account_ids:
            if self._stop.is_set():
                return
            try:
                self.trigger_account(account_id, require_due=True)
            except Exception:
                # 单账号异常不能中断其他账号扫描；具体错误在账号状态中收口。
                continue

    def _claim_account(self, account_id: int, require_due: bool) -> Optional[dict]:
        now = time.time()
        with _db_lock:
            conn = get_db()
            try:
                with conn:
                    if _warmup_engine_taken_over(account_id, connection=conn):
                        return None
                    row = conn.execute(
                        "SELECT * FROM accounts WHERE id=? AND enabled=1 AND deleted_at IS NULL "
                        "AND warmup_enabled=1",
                        (account_id,),
                    ).fetchone()
                    if not row:
                        return None
                    account = dict(row)
                    next_run_at = account.get("warmup_next_run_at")
                    if require_due and (
                        next_run_at is None or float(next_run_at) > now
                    ):
                        return None
                    active = conn.execute(
                        "SELECT id, status FROM runs WHERE account_id=? AND run_kind='warmup' "
                        "AND status IN ('queued','running','stopping','quota_wait') "
                        "ORDER BY created_at DESC LIMIT 1",
                        (account_id,),
                    ).fetchone()
                    if active:
                        conn.execute(
                            "UPDATE accounts SET warmup_next_run_at=NULL, warmup_last_run_id=?, "
                            "warmup_last_status=? WHERE id=?",
                            (active["id"], active["status"], account_id),
                        )
                        return None
                    conn.execute(
                        "UPDATE accounts SET warmup_next_run_at=NULL, warmup_last_attempt_at=?, "
                        "warmup_last_status='preparing', warmup_last_error=NULL WHERE id=?",
                        (now, account_id),
                    )
                    account["warmup_next_run_at"] = None
                    account["warmup_last_attempt_at"] = now
                    return account
            finally:
                conn.close()

    def _select_topic(self, account_id: int) -> Optional[dict]:
        conn = get_db()
        try:
            topics = [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM topics WHERE enabled=1 AND deleted_at IS NULL ORDER BY id"
                ).fetchall()
            ]
            recent_rows = conn.execute(
                "SELECT topic_id FROM runs WHERE account_id=? AND run_kind='warmup' "
                "AND topic_id IS NOT NULL ORDER BY created_at DESC LIMIT 20",
                (account_id,),
            ).fetchall()
        finally:
            conn.close()
        if not topics:
            return None
        recent_ids = [int(row["topic_id"]) for row in recent_rows]
        recent_set = set(recent_ids)
        candidates = [topic for topic in topics if int(topic["id"]) not in recent_set]
        if not candidates and recent_ids:
            # 题库不足时缩小窗口，但只要存在第二题就仍避免连续重复。
            candidates = [topic for topic in topics if int(topic["id"]) != recent_ids[0]]
        return random.choice(candidates or topics)

    def _create_task_and_run(
        self,
        account: dict,
        topic: dict,
        prompt: str,
    ) -> Optional[tuple[str, int, str, str]]:
        """
        为养号创建 task 和 run，并保存已生成的 prompt。

        :param account: 已认领的账号行
        :param topic: 本次养号选择的 topic 行
        :param prompt: 已生成且将实际下发给 worker 的 prompt
        :return: `(run_id, task_id, claude_code_version, claude_effort_level)`；不可创建时返回 None
        """
        run_id = uuid.uuid4().hex[:12]
        claude_effort_level = effective_runtime_effort()
        candidates = _topic_followup_candidates(topic, None, "natural")
        plan = encode_followups(sample_followups(decode_followups(candidates)))
        timing = sample_followup_timing(decode_followups(plan), 1800, TIMEOUT_WRAPUP_SEC)
        with _db_lock:
            conn = get_db()
            try:
                with conn:
                    if _warmup_engine_taken_over(account['id'], connection=conn):
                        return None
                    current = conn.execute(
                        "SELECT * FROM accounts WHERE id=? AND enabled=1 AND deleted_at IS NULL "
                        "AND warmup_enabled=1 AND cc2api_account_id IS ?",
                        (account["id"], account["cc2api_account_id"]),
                    ).fetchone()
                    if not current:
                        return None
                    active = conn.execute(
                        "SELECT id FROM runs WHERE account_id=? AND run_kind='warmup' "
                        "AND status IN ('queued','running','stopping','quota_wait') LIMIT 1",
                        (account["id"],),
                    ).fetchone()
                    if active:
                        return None
                    claude_code_version, version_source = _resolve_account_cli_version(dict(current))
                    cur = conn.execute(
                        "INSERT INTO tasks(topic_no, title, prompt, account_id, topic_id, "
                        "timeout_sec, repeat_n, followup_candidates_json) VALUES(?,?,?,?,?,?,?,?)",
                        (
                            topic["no"],
                            f"[warmup] {topic['title']}",
                            prompt,
                            account["id"],
                            topic["id"],
                            1800,
                            1,
                            candidates,
                        ),
                    )
                    task_id = int(cur.lastrowid)
                    conn.execute(
                        "INSERT INTO runs(id, task_id, account_id, topic_id, status, run_kind, "
                        "claude_code_version, claude_code_version_source, claude_effort_level, followup_plan_json, followup_timing_json) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            run_id,
                            task_id,
                            account["id"],
                            topic["id"],
                            "queued",
                            "warmup",
                            claude_code_version,
                            version_source,
                            claude_effort_level,
                            plan,
                            timing,
                        ),
                    )
                    conn.execute(
                        "UPDATE accounts SET warmup_last_run_id=?, warmup_last_status='queued', "
                        "warmup_last_error=NULL WHERE id=?",
                        (run_id, account["id"]),
                    )
                    return run_id, task_id, claude_code_version, claude_effort_level
            finally:
                conn.close()



    def _record_sync_failure(self, account: dict, exc: Exception) -> None:
        error = _redact_cc2api_error(exc)
        permanent = _cc2api_error_is_permanent(exc)
        with _db_lock:
            conn = get_db()
            try:
                with conn:
                    if _warmup_engine_taken_over(account['id'], connection=conn):
                        return
                    conn.execute(
                        "UPDATE accounts SET warmup_enabled=?, warmup_next_run_at=?, "
                        "warmup_last_status=?, warmup_last_error=? "
                        "WHERE id=? AND cc2api_account_id IS ?",
                        (
                            0 if permanent else 1,
                            None if permanent else time.time() + WARMUP_SYNC_RETRY_SEC,
                            "paused" if permanent else "sync_failed",
                            error,
                            account["id"],
                            account["cc2api_account_id"],
                        ),
                    )
            finally:
                conn.close()

    def _pause_account(self, account: dict, error: str) -> None:
        with _db_lock:
            conn = get_db()
            try:
                with conn:
                    if _warmup_engine_taken_over(account['id'], connection=conn):
                        return
                    conn.execute(
                        "UPDATE accounts SET warmup_enabled=0, warmup_next_run_at=NULL, "
                        "warmup_last_status='paused', warmup_last_error=? "
                        "WHERE id=? AND cc2api_account_id IS ?",
                        (
                            _redact_cc2api_error(error),
                            account["id"],
                            account["cc2api_account_id"],
                        ),
                    )
            finally:
                conn.close()

    def _next_run_at(self, account: dict) -> float:
        low = max(1, int(account.get("warmup_interval_min_hours") or 3))
        high = max(low, int(account.get("warmup_interval_max_hours") or low))
        return time.time() + random.uniform(low * 3600, high * 3600)

    def _recover_stale_runs(self) -> None:
        stale_runs: list[tuple[str, Optional[int]]] = []
        with _db_lock:
            conn = get_db()
            try:
                with conn:
                    rows = conn.execute(
                        "SELECT r.id, a.cc2api_account_id FROM runs r "
                        "LEFT JOIN accounts a ON a.id=r.account_id "
                        "WHERE r.run_kind='warmup' "
                        "AND r.status IN ('queued','running','stopping')"
                    ).fetchall()
                    stale_runs = [
                        (str(row["id"]), row["cc2api_account_id"])
                        for row in rows
                    ]
                    run_ids = [run_id for run_id, _binding_id in stale_runs]
                    if run_ids:
                        placeholders = ",".join("?" for _ in run_ids)
                        conn.execute(
                            f"UPDATE runs SET status='failed', ended_at=?, "
                            f"error='orchestrator 重启，旧养号 run 已收口' "
                            f"WHERE id IN ({placeholders})",
                            (time.time(), *run_ids),
                        )
            finally:
                conn.close()
        for run_id, binding_id in stale_runs:
            self.handle_run_terminal(run_id, binding_id)


# ============== FastAPI ==============
def _project_review_refresh(account: dict) -> bool:
    """沿实际归属处理原所有者评审刷新，保持原异步维护合同。

    :param account: 原当前账号。
    :return: 是否仍在等待原所有者维护。
    """
    if account_runtime is None:
        return False
    if cluster_runner and account.get('cc2api_account_id') is None and cluster_runner.routes(account):
        if cluster_runner.credentials is None:
            return True
        return cluster_runner.credentials.retry_review(account)
    return account_runtime.reviews.retry_owner_refresh(account,_refresh_project_review_owner)


def _refresh_project_review_owner(account: dict, request: dict) -> None:
    """复用原owner锁重读身份后，处理私有评审401的强制刷新。

    :param account: 待办账号，仅用ID和名称定位原所有者。
    :param request: 原线程冻结的刷新请求，不能让旧回调处理新待办。
    :return: None；身份或环境变化时保留待办错误。
    """
    with _oauth_owner_lock(str(account['name'])):
        connection = get_db()
        try:
            row = _get_available_account(connection,int(account['id']))
            environment = connection.execute('SELECT environment_id,generation FROM account_environments WHERE account_id=?',
                (account['id'],)).fetchone()
        finally:
            connection.close()
        if not row or not account_runtime:
            raise ValueError('原评审账号已经不可用')
        current = dict(row)
        state = account_runtime.reviews.owner_refresh_state(current)
        if (not state or state['status']=='error' or current['name']!=account['name']
                or state['request_id']!=request['request_id'] or state['identity']!=request['identity']
                or state['environment_id']!=request['environment_id'] or state['environment_generation']!=request['environment_generation']
                or not environment or state['environment_id']!=environment['environment_id']
                or state['environment_generation']!=environment['generation']):
            raise ValueError('评审刷新原身份或环境代次已经变化')
        if current.get('cc2api_account_id') is not None:
            _sync_bound_account_credentials_locked(current,600,force_refresh=True)
        elif not runner.refresh_account_oauth_token(current,force_refresh=True):
            raise ValueError('原所有者未完成请求的强制刷新')


def _project_admission(account: dict, run_id: str) -> bool:
    """在环境准备后只读复核共同门禁。

    :param account: 当前可用账号。
    :param run_id: 本次运行。
    :return: 是否仍可开始正式执行。
    """
    if (not update_open() and not UPDATE_GATE.continuing()) or not _account_run_window(account)["allowed"]:
        return False
    if not quota_guard:
        return True
    connection = get_db()
    try:
        run = connection.execute("SELECT quota_attempt FROM runs WHERE id=?", (run_id,)).fetchone()
    finally:
        connection.close()
    if run is None:
        return False
    state = quota_guard.snapshot(account)
    policy = quota_guard.policy_snapshot(account, "normal", _quota_source(run_id, run["quota_attempt"]), quota_state=state)
    return not state.get("blocked") and not state.get("account_error") and not policy.get("blocked")


def _project_review_admission(account: dict) -> dict:
    """评审只读准入在账号所属节点核对实际资源和原所有者待办。

    :param account: 原可用账号。
    :return: 原allowed/blocked/message。
    """
    if account_runtime is None:
        return {'allowed':False,'blocked':False,'message':'账号运行时正在准备'}
    if cluster_service and cluster_service.store.assignment(account['id'])['kind']=='ssh':
        if cluster_terminal_sessions is None or cluster_terminal_sessions.ledger.active(account['id']):
            return {'allowed':False,'blocked':False,'message':'等待原节点CLI及恢复作业严格释放'}
        connection=get_db()
        try:
            row=connection.execute('SELECT * FROM account_environments WHERE account_id=?',(account['id'],)).fetchone()
        finally:
            connection.close()
        if row is None:
            return {'allowed':False,'blocked':False,'message':'等待原节点账号环境准备'}
        version,_=_resolve_account_cli_version(account)
        return cluster_service.review_admission(dict(row),account_runtime,version,_quota_identity(account))
    return account_runtime.reviews.admission(account)


def _remote_cli_admission(account: dict, scope: ExecutionScope) -> None:
    """原待评审优先级在新Scope落账前核对，避免排队被误写成关闭尝试。

    :param account: 原可用账号。
    :param scope: 即将登记的新CLI来源。
    :return: None；原评审等待时拒绝新普通CLI。
    """
    if account_runtime is None or not account_runtime.reviews.pending(account['id']):
        return
    source=re.fullmatch(r'run:([a-f0-9]{12}):([0-9]+)',scope.source)
    if source:
        connection=get_db()
        try:
            run=connection.execute('SELECT account_id,quota_attempt,run_kind FROM runs WHERE id=?',(source[1],)).fetchone()
        finally:
            connection.close()
        if (run and run['account_id']==account['id'] and run['quota_attempt']==int(source[2]) and run['run_kind']=='project_review'):
            return
    raise RuntimeBusy('账号已有有效待评审，请先排空原CLI并执行私有评审')


def _project_execution_settings(account: Optional[dict] = None) -> dict:
    """冻结新项目尝试的 CLI、思考等级和模型。

    :param account: 已核对的执行账号；旧内部调用允许不提供。
    :return: 与既有调度器载荷一致的版本及来源快照。
    """
    version, source = _resolve_account_cli_version(account or {})
    return {"claude_code_version": version, "claude_code_version_source": source,
        "claude_effort_level": effective_runtime_effort(), "execution_model": effective_runtime_model()}


def _project_schedule_admission(account: dict) -> dict:
    """只读汇总新计划的窗口、额度和环境门禁，不发起上游探测。

    :param account: 当前账号。
    :return: 放行状态及可公开等待原因，额度阈值继承账号设置。
    """
    window = _account_run_window(account)
    state = quota_guard.snapshot(account) if quota_guard else {}
    policy = quota_guard.policy_snapshot(account, "normal", quota_state=state) if quota_guard else {}
    connection = get_db()
    try:
        environment = connection.execute("SELECT state,environment_id FROM account_environments WHERE account_id=?", (account["id"],)).fetchone()
    finally:
        connection.close()
    message = (state.get("message") or "账号额度或认证门禁尚未解除" if state.get("blocked") or state.get("account_error") else
        policy.get("message") if policy.get("blocked") else _window_message(window) if not window["allowed"] else
        "账号环境等待对账" if environment and environment["state"] in ("reconcile", "cli_reconcile", "rebuilding") else "")
    if not update_open():
        message = '平台正在维护，等待更新完成后继续调度'
    if not message and login_manager and login_manager.has_active_name(str(account["name"])):
        message = "账号正在登录或重新授权"
    jobs = account_runtime.environment_jobs(environment["environment_id"]) if account_runtime and environment else []
    if not message and any(not job.get("shared_cli") for job in jobs):
        message = "等待账号独占 CLI 作业结束"
    if not message and len(jobs) >= PER_ACCOUNT_CONCURRENCY:
        message = "等待账号 CLI 容量"
    return {"allowed": not bool(message), "message": message, "run_window": window,
        "quota_policy": {key: policy.get(key) for key in ("enabled", "hit", "limits", "resume_at", "message")},
        "quota_source": "account", "account_concurrency_limit": PER_ACCOUNT_CONCURRENCY, "cli_active": len(jobs)}


def _project_execution_control(run_id: str, quota_attempt: int, operation: str) -> dict:
    """按 Run 与额度代次定向控制当前作业，禁止按任意容器首项猜测。

    :param run_id: 原运行。
    :param quota_attempt: 当前额度代次。
    :param operation: freeze 或 resume。
    :return: 内核核对后的进程证明。
    """
    source = _quota_source(run_id, quota_attempt)
    if cluster_runner:
        row=cluster_runner.for_run(run_id)
        if row is not None:
            if row['source']!=source or row['record']['work']['id']!=run_id:
                raise ValueError('原节点项目控制代次已经变化')
            return cluster_runner.sessions.control(row['operation_id'],operation)
    jobs = []
    if account_runtime:
        with account_runtime.lock:
            jobs = [job for job in account_runtime.jobs.values() if job.get("run_id") == run_id and job.get("source") == source]
    if len(jobs) != 1:
        raise ValueError("当前计划的独立执行证明缺失或冲突")
    return account_runtime.control_execution(jobs[0]["token"], operation)


runner: Optional[Runner] = None
scheduler: Optional[Scheduler] = None
login_manager: Optional[LoginManager] = None
continue_manager: Optional[ContinueManager] = None
oauth_refresh_scheduler: Optional[OAuthRefreshScheduler] = None
warmup_scheduler: Optional[WarmupScheduler] = None
quota_guard: Optional[QuotaGuard] = None
account_runtime: Optional[AccountRuntime] = None
cluster_service: Optional[ClusterService] = None
cluster_terminal_sessions: Optional[TerminalSessions] = None
cluster_runner: Optional[ClusterRunner] = None
cluster_logins: Optional[ClusterAccountLogins] = None
cluster_bound_logins: Optional[ClusterBoundAccountLogins] = None
cluster_draft_logins: Optional[ClusterDraftLogins] = None
cluster_continues: Optional[ClusterContinues] = None
migration_operations: Optional[MigrationOperations] = None
agy_migrations: Optional[MigrationOperations] = None
agy_placement: Optional[AgyPlacement] = None
credential_ownership: Optional[CredentialOwnership] = None
project_iterations: Optional[ProjectIterationManager] = None
project_iteration_error: Optional[str] = None
project_requester_settings: Optional[ProjectRequesterSettings] = None
projects_service: Optional[ProjectsService] = None
warmup_pi_service: Optional[ProjectsService] = None
pi_owners: Optional[AccountPiOwners] = None


def _warmup_engine_taken_over(account_id: int, *, connection=None) -> bool:
    """在旧回调已有事务内检查独立工程养号配置，避免旧题库回调改写新计划。

    :param account_id: 原账号。
    :param connection: 已有 SQLite 连接，传入时不另取数据库锁。
    :return: 是否已由新工程空间接管。
    """
    if not warmup_pi_service:
        return False
    owned = connection is None
    connection = get_db() if owned else connection
    try:
        return connection.execute('SELECT 1 FROM warmup_projects_agents WHERE account_id=?', (account_id,)).fetchone() is not None
    finally:
        if owned:
            connection.close()


def _projects_account(account_id: int) -> dict | None:
    """读取仍可使用的账号，不发出模型或认证请求。

    :param account_id: 账号 ID。
    :return: 最新账号行或 None。
    """
    connection = get_db()
    try:
        row = _get_available_account(connection, account_id)
        return dict(row) if row else None
    finally:
        connection.close()


def _pi_admission(account: dict, work: dict | None, *, admitted_round: bool = False, snapshot_only: bool = False) -> dict:
    """核对 Pi 工作共用门禁，已开始的养号轮可完成本轮但不能绕过真正耗尽。

    :param account: 当前账号。
    :param work: 当前新架构工作，可为空。
    :param admitted_round: 是否为已认领且开始的完整养号轮。
    :param snapshot_only: 页面只读取已持久的观察，不等待全局消费锁或重写额度文件。
    :return: 是否放行、机器可读原因、是否可被动重试及可信恢复时间。
    """
    if not account or not _projects_account(account['id']):
        return {'allowed': False, 'reason': 'account_disabled', 'retryable': False,
            'retry_at': None, 'message': '账号已整体停用'}
    if not admitted_round and not update_open():
        return {'allowed': False, 'reason': 'system_maintenance', 'retryable': True,
            'retry_at': None, 'message': '平台正在维护，等待更新完成后继续', 'quota': None, 'window': None}
    if credential_ownership:
        try:
            credential_ownership.guard(account)
        except ValueError as error:
            return {'allowed': False, 'reason': 'credential_ownership', 'retryable': False,
                'retry_at': None, 'message': str(error)}
    window = _account_run_window(account)
    public_quota = None
    if quota_guard:
        if not snapshot_only:
            quota_guard.consume(account)
        state = quota_guard.snapshot(account)
        source = json.loads(work['runtime_json']).get('source') if work and work.get('runtime_json') else None
        policy = quota_guard.policy_snapshot(account, 'warmup', source, quota_state=state)
        public_quota = {'known': state.get('known', False), 'source': state.get('source'),
            'observed_at': state.get('observed_at'), 'windows': state.get('windows', {}),
            'limits': policy.get('limits', {}), 'hit': policy.get('hit', [])}
        if admitted_round:
            # 软阈值只决定是否开启下一轮；共同耗尽的持久恢复机会仍由原协议控制。
            policy = quota_guard._policy_decision(state, {'five_hour': None, 'seven_day': None},
                'normal', source, policy.get('admission'))
    if not window['allowed']:
        return {'allowed': False, 'reason': 'window', 'retryable': True,
            'retry_at': window.get('next_open_at'), 'message': _window_message(window),
            'window': window, 'quota': public_quota}
    if quota_guard:
        if state.get('account_error'):
            return {'allowed': False, 'reason': 'account_error', 'retryable': False, 'retry_at': None,
                'message': state.get('message') or '账号异常，需要重新授权或人工核实', 'quota': public_quota}
        blockers = [value for value in (state, policy) if value.get('blocked')]
        if blockers:
            resets = [quota_timestamp(value.get('resume_at')) for value in blockers]
            return {'allowed': False, 'reason': 'quota', 'retryable': True,
                'retry_at': max(resets) if all(value is not None for value in resets) else None,
                'message': state.get('message') or policy.get('message') or '等待被动额度更新或窗口重置',
                'quota': public_quota}
    if login_manager and login_manager.has_active_name(account['name']):
        return {'allowed': False, 'reason': 'login', 'retryable': True, 'retry_at': None,
            'message': '账号正在登录或重新授权', 'quota': public_quota, 'window': window}
    connection = get_db()
    try:
        environment = connection.execute('SELECT state FROM account_environments WHERE account_id=?', (account['id'],)).fetchone()
    finally:
        connection.close()
    if environment and environment['state'] in ('reconcile', 'cli_reconcile', 'rebuilding'):
        return {'allowed': False, 'reason': 'environment', 'retryable': False, 'retry_at': None,
            'message': '账号环境需要先完成对账', 'quota': public_quota, 'window': window}
    return {'allowed': True, 'reason': 'allowed', 'retryable': False, 'retry_at': None,
        'message': None, 'quota': public_quota, 'window': window}


def _projects_admission(account: dict, work: dict | None, *, snapshot_only: bool = False) -> dict:
    """核对工程门禁。:param account: 账号。:param work: 原工作。:param snapshot_only: 是否仅供页面读取。:return: 准入判定。"""
    return _engineering_pi_admission(account, work, 'projects', snapshot_only=snapshot_only)


def _warmup_projects_admission(account: dict, work: dict | None, *, snapshot_only: bool = False) -> dict:
    """核对工程养号门禁。:param account: 账号。:param work: 原工作。:param snapshot_only: 是否仅供页面读取。:return: 准入判定。"""
    blocker = warmup_migration_blocker(get_db, account['id'])
    if blocker:
        return {'allowed': False, 'reason': 'legacy_warmup', 'retryable': False, 'retry_at': None, 'message': blocker}
    return _engineering_pi_admission(account, work, 'warmup', snapshot_only=snapshot_only)


def _engineering_pi_admission(account: dict, work: dict | None, namespace: str, *, snapshot_only: bool = False) -> dict:
    """从模型思考阶段就保护账号互斥，两个工程空间不能抢占旧执行或彼此。

    :param account: 当前账号。
    :param work: 当前空间的工作。
    :param namespace: 受控的 projects 或 warmup。
    :param snapshot_only: 页面读取不等待运行时长锁；锁忙时明确返回状态暂不可读。
    :return: 共同门禁和独占运行判定。
    """
    if not account or not _projects_account(account['id']):
        return {'allowed': False, 'reason': 'account_disabled', 'retryable': False,
            'retry_at': None, 'message': '账号已整体停用'}
    source = json.loads(work['runtime_json']).get('source') if work and work.get('runtime_json') else None
    owner = pi_owners.owner(account['id']) if pi_owners else None
    preparing_source = None
    connection = get_db()
    try:
        if (work and not work.get('runtime_json') and work.get('account_id') == account['id']
                and owner and owner['kind'] == namespace):
            table = 'projects_agents' if namespace == 'projects' else 'warmup_projects_agents'
            controller = connection.execute('SELECT generation,current_work_id,status FROM ' + table + ' WHERE account_id=?',
                (account['id'],)).fetchone()
            # 恢复期间工作行仍可能保存旧代次，只有当前控制者与目标指针能证明这次准备属于自己。
            if (controller and controller['current_work_id'] == work.get('id')
                    and controller['generation'] == owner['generation'] and controller['status'] in ('running', 'waiting')):
                preparing_source = f"{namespace}:{work['id']}:{owner['generation']}"
        legacy = connection.execute("SELECT 1 FROM runs WHERE account_id=? "
            "AND status IN ('queued','running','stopping','quota_wait') LIMIT 1", (account['id'],)).fetchone()
    finally:
        connection.close()
    quota_work, other_job = work, False
    cli_capacity = None
    if account_runtime:
        if not account_runtime.lock.acquire(blocking=not snapshot_only):
            return {'allowed': False, 'reason': 'unavailable', 'retryable': True, 'retry_at': None,
                'message': '执行状态正在更新，请稍后刷新', 'cli_capacity': None}
        try:
            jobs = [job for job in account_runtime.jobs.values() if job['row']['account_id'] == account['id']]
            # 复用当前锁内登记，容量观察不额外访问Docker或触发执行。
            cli_capacity = {'active': len(jobs), 'limit': PER_ACCOUNT_CONCURRENCY}
            own_jobs = [job for job in jobs if preparing_source and job['source'] == preparing_source]
            if own_jobs:
                source = preparing_source
                # 只有已真实认领的精确作业可沿用自己的单次恢复许可；仅有 Pi 所有者不能虚构来源。
                if any(job.get('claimed') is True for job in own_jobs):
                    quota_work = {**work, 'runtime_json': json.dumps({'source': source})}
            other_job = any(job['source'] != source for job in jobs)
        finally:
            account_runtime.lock.release()
    if cluster_terminal_sessions:
        try:
            remote_jobs = cluster_terminal_sessions.ledger.active(account['id'])
        except ValueError:
            return {'allowed': False, 'reason': 'environment', 'retryable': False, 'retry_at': None,
                'message': '账号节点执行记录需要核对', 'cli_capacity': cli_capacity}
        if cli_capacity is not None:
            cli_capacity['active'] += len(remote_jobs)
        own_remote = [row for row in remote_jobs if row['source'] in (source, preparing_source)]
        if own_remote:
            original = own_remote[0]
            proof = original['record']['grant']
            if original['phase'] == 'reconcile' or original['phase'] == 'stopping' or proof and proof['not_after'] <= time.time():
                return {'allowed': False, 'reason': 'environment', 'retryable': False, 'retry_at': None,
                    'message': '原节点执行停止或输入许可需要先核对', 'cli_capacity': cli_capacity}
            source = original['source']
            if original['record']['grant'] is not None:
                quota_work = {**work, 'runtime_json': json.dumps({'source': source})}
        other_job = other_job or any(row['source'] != source for row in remote_jobs)
    gate = _pi_admission(account, quota_work, snapshot_only=snapshot_only)
    gate['cli_capacity'] = cli_capacity
    if not gate['allowed']:
        return gate
    busy = bool(legacy) or other_job or bool(continue_manager and continue_manager.has_active_account(account['id']))
    if busy or owner and owner['kind'] != namespace:
        return {**gate, 'allowed': False, 'reason': 'busy', 'retryable': True, 'retry_at': time.time() + 60,
            'message': '账号已有执行，等待原工作结束后继续工程迭代'}
    return gate






def _merge_native_quota(current: dict, identity: str, facts: dict, observed: float) -> None:
    """合并已完成各业务原会话证明的原生拒绝，复用共同被动额度协议。

    :param current: 锁内有效账号。
    :param identity: 已核对的当前账号身份。
    :param facts: 原生结构化错误。
    :param observed: 原始可信观察时间。
    :return: None；只读取原额度证据。
    """
    quota_guard.consume(current)
    with quota_guard._lock:
        state = quota_guard.snapshot(current)
        error = facts.get('account_error')
        if error in ('account_on_hold', 'invalid_grant'):
            # 原生旧认证错误不能覆盖后来正常响应确认的可用身份。
            if observed >= float(state.get('observed_at') or 0):
                quota_guard.record_auth_failure(current, error)
            return
        if facts.get('quota_limited') is not True:
            return
        window = facts.get('window')
        window = window if window in ('five_hour', 'seven_day') else 'unknown'
        if window == 'unknown' and observed < float(state.get('observed_at') or 0):
            return
        rejected = {'observed_at': observed, 'rejected': True, 'exhausted': True}
        reset = quota_timestamp(facts.get('retry_at'))
        horizon = 6 * 3600 if window == 'five_hour' else 8 * 86400
        if reset is not None and observed < reset <= observed + horizon:
            rejected.update(reset_at=reset, resets_at=datetime.fromtimestamp(reset, timezone.utc).isoformat())
        # 保留原生时间；用当前时间重发旧拒绝会错误覆盖后续允许证据。
        quota_guard._observe(current, identity, {'windows': {window: rejected},
            'observed_at': observed, 'allowed': False, 'origin': 'cli'})
        quota_guard._publish(current)


def _projects_native_quota(account: dict, source: str, facts: dict) -> None:
    """把精确原生执行的结构化拒绝补证合并到共享被动门禁，不发起任何网络探测。

    :param account: 原终端登记的账号快照。
    :param source: 经过终端适配器核对的 projects 工作和执行代次。
    :param facts: 原生错误类别、真实观察时间、可选可信重置与去重键。
    :return: None；旧账号身份、旧代次或早于新允许事实的认证错误均不生效。
    """
    _engineering_native_quota(account, source, facts, 'projects')


def _warmup_projects_native_quota(account: dict, source: str, facts: dict) -> None:
    """仅合并独立工程养号空间的精确执行证据。:param account: 账号。:param source: 原执行。:param facts: 结构化事实。:return: None。"""
    _engineering_native_quota(account, source, facts, 'warmup')


def _engineering_native_quota(account: dict, source: str, facts: dict, namespace: str) -> None:
    """按可信空间绑定工程原生证明，禁止跨空间借用工作或执行代次。

    :param account: 原账号。
    :param source: 原生执行来源。
    :param facts: 结构化额度或认证补证。
    :param namespace: 固定工程空间。
    :return: None。
    """
    table = {'projects': 'projects_work', 'warmup': 'warmup_projects_work'}[namespace]
    if not quota_guard or not isinstance(facts, dict):
        return
    match = re.fullmatch(namespace + r':([a-f0-9]{32}):([1-9][0-9]*)', source)
    observed = quota_timestamp(facts.get('observed_at'))
    if not match or observed is None or observed > time.time() + 5:
        return
    with _oauth_owner_lock(str(account['name'])):
        current = _projects_account(account['id'])
        if not current:
            return
        connection = get_db()
        try:
            work = connection.execute('SELECT account_id,generation,account_identity,runtime_json,'
                'segment_started_at,status FROM ' + table + ' WHERE id=?', (match[1],)).fetchone()
        finally:
            connection.close()
        identity = _quota_identity(current)
        if (not work or work['account_id'] != account['id'] or work['generation'] != int(match[2])
                or work['status'] not in ('running', 'verifying') or work['account_identity'] != identity
                or _quota_identity(account) != identity or not work['segment_started_at']
                or observed < work['segment_started_at']):
            return
        runtime = json.loads(work['runtime_json']) if work['runtime_json'] else {}
        if runtime.get('source') != source:
            return
        _merge_native_quota(current, identity, facts, observed)






def _projects_quota_context(account: dict, source: str, flows: Path, controls: Path) -> dict:
    """为新控制者登记正式 CLI 的本地被动额度证据。

    :param account: 当前账号。
    :param source: 精确工作代次。
    :param flows: 当前运行证据目录。
    :param controls: 网络进程可发布暂停信号的位置。
    :return: 额度采集环境，不主动探测模型。
    """
    if quota_guard and not quota_guard.admit(account, source, warmup=True, workload='warmup'):
        raise RuntimeBusy('正式执行的额度恢复机会尚不可领取')
    try:
        return quota_guard.prepare(account, source, flows, controls, warmup=True) if quota_guard else {}
    except Exception:
        if quota_guard:
            quota_guard.release(account, source, unstarted=True)
        raise


def _projects_quota_release(account: dict, source: str, unstarted: bool) -> None:
    """仅在精确 CLI 收口后归还其额度认领。

    :param account: 执行账号。
    :param source: 精确工作代次。
    :param unstarted: 是否已确认没有启动正式执行。
    :return: None。
    """
    if quota_guard:
        quota_guard.release(account, source, unstarted=unstarted)


def _projects_credentials(account: dict) -> None:
    """启动前从唯一权威所有者同步绑定凭据，保持现有锁序。

    :param account: 当前账号。
    :return: None。
    """
    if account.get('cc2api_account_id') is not None:
        with _oauth_owner_lock(account['name']):
            _sync_bound_account_credentials_locked(account, OAUTH_REFRESH_BUFFER_SEC)


def _remote_projects_quota_admit(account: dict, source: str) -> str:
    """从原中央额度所有者认领节点工程执行，保留原身份和恢复机会。

    :param account: 原已登记执行账号。
    :param source: 原projects或warmup工作和代次。
    :return: 本次真实额度认领的中央身份。
    """
    with _oauth_owner_lock(account['name']):
        return _remote_execution_quota_admit_locked(account, source)


def _remote_execution_quota_admit_locked(account: dict, source: str) -> str:
    """在原owner锁内认领节点执行，原Runner保持已有锁序。

    :param account: 原冻结账号。
    :param source: 原工程或Run尝试来源。
    :return: 原中央额度身份。
    """
    run_source = re.fullmatch(r'run:([a-f0-9]{12}):([0-9]+)', source)
    continue_source = re.fullmatch(r'continue:([a-f0-9]{12}):([0-9]+)', source)
    if (not re.fullmatch(r'(projects|warmup):[a-f0-9]{32}:[1-9][0-9]*', source) and run_source is None and continue_source is None
            or quota_guard is None):
        raise ValueError('原远程工程额度来源或所有者无效')
    current = _projects_account(account['id'])
    if current is None or current['name'] != account['name'] or current.get('cc2api_account_id') != account.get('cc2api_account_id'):
        raise ValueError('远程工程认领前账号或网关绑定已变化')
    if credential_ownership:
        credential_ownership.guard(current, source)
    workload = 'warmup'
    if continue_source is not None:
        if continue_manager is None:
            raise ValueError('原续聊所有者尚未就绪')
        with continue_manager._lock:
            matches = [run_id for run_id, sid in continue_manager._run_locks.items() if sid == continue_source[1]]
            session = continue_manager.sessions.get(continue_source[1])
            if (len(matches) != 1 or session is None and int(continue_source[2]) != 0
                    or session is not None and (session.account_id != current['id'] or session.generation != int(continue_source[2])
                        or session.status not in ('running', 'quota_wait'))):
                raise ValueError('原续聊控制代次或持有者已变化')
        connection = get_db()
        try:
            run = connection.execute('SELECT account_id FROM runs WHERE id=? AND deleted_at IS NULL', (matches[0],)).fetchone()
        finally:
            connection.close()
        if run is None or run['account_id'] != current['id'] or not _account_run_window(current)['allowed']:
            raise ValueError('原续聊账号、运行或允许窗口已变化')
        workload = None
    if run_source is not None:
        connection = get_db()
        try:
            run = connection.execute('SELECT account_id,quota_attempt,run_kind,status FROM runs WHERE id=?', (run_source[1],)).fetchone()
        finally:
            connection.close()
        if (run is None or run['account_id'] != current['id'] or run['quota_attempt'] != int(run_source[2])
                or run['status'] != 'running'):
            raise ValueError('原远程Run尝试在额度认领前发生变化')
        workload = _execution_workload(run['run_kind'])
        if run['run_kind'] in PROJECT_RUN_KINDS and (project_iterations is None or not project_iterations.can_start(run_source[1])):
            raise RuntimeBusy('原节点项目的批次或准入状态已经变化')
    if not quota_guard.admit(current, source, warmup=workload == 'warmup', workload=workload):
        raise RuntimeBusy('正式执行的额度恢复机会尚不可领取')
    return _quota_identity(current)


def _complete_remote_run_recovery(run_id: str, attempt: int, account: dict) -> None:
    """实际节点与许可均收口后，由原Scheduler保存运行和批次结果。

    :param run_id: 原Run。
    :param attempt: 原额度尝试。
    :param account: 原账号。
    :return: None；新尝试已替换旧指针时保持当前状态。
    """
    current = scheduler._get_run_state(run_id)
    if current is None or current['quota_attempt'] != attempt:
        return
    if quota_guard._cancel_changed_identity(current, account):
        current = scheduler._get_run_state(run_id)
        if current is None:
            return
    if current['status'] in ('queued', 'running', 'stopping'):
        state = quota_guard.snapshot(account)
        workload = _execution_workload(current['run_kind'])
        threshold = (quota_guard.warmup_snapshot(account)['enabled'] if workload == 'warmup'
            else quota_guard.policy_snapshot(account, 'normal')['blocked'] if workload == 'normal' else False)
        if current.get('stop_requested_at') is not None or current['status'] == 'stopping':
            scheduler._update_attempt(run_id, attempt, status='stopped', ended_at=time.time())
        elif state.get('exhausted') or state.get('account_error') or attempt or threshold:
            scheduler._mark_quota_wait(run_id, account, attempt)
        else:
            scheduler._update_attempt(run_id, attempt, status='failed',
                error='服务重启前节点执行已中断，原作业已实际收口', ended_at=time.time())
        current = scheduler._get_run_state(run_id)
    if current is None or current['quota_attempt'] != attempt:
        return
    if project_iterations and current['run_kind'] in PROJECT_RUN_KINDS:
        cleanup_error=None
        try:
            runner.cleanup_quota_run(run_id)
        except Exception as error:
            cleanup_error='原项目执行证据需要核对：'+type(error).__name__
        project_iterations.execution_released(run_id,attempt,cleanup_error)
    scheduler._update_batch_item_for_run(run_id, current['status'])
    if warmup_scheduler:
        warmup_scheduler.handle_run_terminal(run_id, account.get('cc2api_account_id'))


def _complete_remote_continue_recovery(operation_id: str) -> None:
    """实际停止确认后清理仍登记的原续聊。:param operation_id: 原执行。:return: None。"""
    if continue_manager is None:
        return
    with continue_manager._lock:
        sessions = [session for session in continue_manager.sessions.values()
            if session.worker_id == 'remote-continue:' + operation_id]
    for session in sessions:
        continue_manager.cleanup(session.sid)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global agy_placement, agy_migrations
    global runner, scheduler, login_manager, continue_manager, oauth_refresh_scheduler, warmup_scheduler, quota_guard, account_runtime, cluster_service, cluster_terminal_sessions, cluster_runner, cluster_logins, cluster_bound_logins, cluster_draft_logins, cluster_continues, migration_operations, credential_ownership, project_iterations, project_iteration_error, project_requester_settings, projects_service, warmup_pi_service, pi_owners
    if V3_ENABLED and os.environ.get('V3_UPDATE_GATE_DIR') and UPDATE_GATE.state()['phase'] not in ('idle', 'blocked'):
        raise RuntimeError('平台维护状态需要先对账，暂停初始化')
    if V3_ENABLED and os.environ.get('V3_ORCHESTRATOR_GATEWAY_DEPENDENCY') == 'service_started':
        await wait_for_gateway_start(CC2API_BASE_URL)
    init_db()
    PROFILES_DIR.mkdir(parents=True, exist_ok=True)
    FLOWS_DIR.mkdir(parents=True, exist_ok=True)
    WORKSPACES_DIR.mkdir(parents=True, exist_ok=True)
    CA_DIR.mkdir(parents=True, exist_ok=True)
    runner = Runner()
    cluster_service = (ClusterService(ClusterStore(get_db, _db_lock), BENCH_DATA, runner.client,
        Path(os.environ.get('V3_CLUSTER_TRANSPORT_DIR', str(BENCH_DATA / 'cluster-transport')))) if V3_ENABLED else None)
    cluster_terminal_sessions = None
    cluster_runner = None
    cluster_logins = None
    cluster_bound_logins = None
    cluster_draft_logins = None
    cluster_continues = None
    migration_operations = None
    agy_migrations = agy_placement = None
    if V3_ENABLED:
        account_runtime = AccountRuntime(runner.client, BENCH_DATA, HOST_BENCH_DATA, get_db, derive_v3_fingerprint, cc2api_client,
            _quota_identity, placement=cluster_service.admit_local, locality=cluster_service.owns_local)
        credential_ownership = CredentialOwnership(account_runtime, cc2api_client, get_db, _db_lock,
            read_profile=_read_bench_profile_identity, mirror=_sync_cc2api_credentials_to_profile,
            mirror_locked=_sync_cc2api_credentials_to_profile_locked, profile_lock=_profile_lock,
            identity=_v3_cli_identity, read_identity=_v3_cli_identity_readonly,
            validate=_validate_cc2api_identity, find=_find_cc2api_account_for_profile,
            idle=_require_oauth_owner_transition_idle, available=_require_cc2api_binding_available,
            creation_payload=_cc2api_creation_payload, refresh=runner.refresh_account_oauth_token,
            read_material=_read_current_owner_material,read_bound_identity=_read_remote_bound_identity,
            reauth_idle=_remote_reauth_idle,reauth_publish=_remote_reauth_publish,
            transition=_account_owner_transition,sync_bound=_sync_owner_credentials,matched_identity=_v3_matched_cli_identity,
            prepare_initial=_prepare_initial_remote_owner)
        account_runtime.credential_ownership = credential_ownership
        account_runtime.cluster_service = cluster_service
        migration_operations = MigrationOperations(MigrationCoordinator(cluster_service, account_runtime,
            cc2api_client, _quota_identity, _node_migration_guard))
        agy_placement = AgyPlacement(cluster_service, account_runtime)
        agy_migrations = MigrationOperations(AgyMigrationCoordinator(agy_placement))
        account_runtime.reconcile()
        account_runtime.start()
    scheduler = Scheduler(runner)
    login_manager = LoginManager(runner.client)
    continue_manager = ContinueManager(runner)
    oauth_refresh_scheduler = OAuthRefreshScheduler(runner)
    warmup_scheduler = WarmupScheduler(scheduler)
    quota_guard = QuotaGuard(runner)
    project_iterations = None
    project_iteration_error = None
    projects_service = None
    warmup_pi_service = None
    pi_owners = AccountPiOwners()
    project_requester_settings = ProjectRequesterSettings(BENCH_DATA / 'settings/project-requester.json')
    if account_runtime:
        library = None
        expects_prepared_library = bool(os.environ.get('V3_PREPARED_PROJECT_LIBRARY_IMAGE'))
        try:
            if expects_prepared_library:
                library = load_prepared_library(PROJECT_LIBRARY_DIR, BENCH_DATA)
            else:
                library = ProjectLibrary(PROJECT_LIBRARY_DIR).install(BENCH_DATA)
        except (ValueError, OSError) as error:
            if expects_prepared_library and UPDATE_GATE.state()['phase'] == 'blocked':
                raise RuntimeError('候选项目库准备结果不可用') from error
            # 当前内容准入失败不能遮住已冻结的历史发布、实例与成果。
            project_iteration_error = "项目内容库不可用：" + str(error)[:300]
        try:
            project_iterations = ProjectIterationManager(BENCH_DATA, library, get_db, _db_lock,
                scheduler.submit, _project_execution_settings, _quota_identity, _stop_project_run,
                ProjectVerifier(runner.client, BENCH_DATA, HOST_BENCH_DATA, account_runtime.image), scheduler.is_executing,
                admission=_project_admission, execution_control=_project_execution_control,
                schedule_admission=_project_schedule_admission, concurrency_limit=PER_ACCOUNT_CONCURRENCY,
                library_installed=True)
            project_iterations.dialogue = project_requester_settings.client()
            account_runtime.set_project_iterations(project_iterations)
            project_iterations.review_admission=_project_review_admission
            project_iterations.review_refresh = _project_review_refresh
        except (ValueError, OSError) as error:
            # 新内容损坏只隔离新入口，原题库执行仍可使用。
            project_iteration_error = "项目内容库不可用：" + str(error)[:300]
    if account_runtime and cluster_service:
        cluster_terminal_sessions = TerminalSessions(NodeExecutions(cluster_service.store, account_runtime.release_id),
            cluster_service, account_runtime, cc2api_client, _remote_projects_quota_admit, _projects_quota_release,
            run_quota_admit=_remote_execution_quota_admit_locked,admission=_remote_cli_admission)
        remote_quota = RemoteTerminalQuota(cluster_terminal_sessions, quota_guard, _quota_identity)
        cluster_terminal_sessions.quota_refresh = remote_quota.refresh
        cluster_terminal_sessions.quota_finalize = remote_quota.finalize
        cluster_terminal_sessions.recover()
        cluster_runner = ClusterRunner(cluster_terminal_sessions, _quota_identity)
        cluster_runner.owners=RemoteOwnerTransitions(cluster_terminal_sessions,credential_ownership,_read_bench_profile_identity)
        cluster_runner.credentials=RemoteCredentialRefresh(cluster_terminal_sessions,credential_ownership,
            _oauth_owner_lock,_quota_identity,lambda account:_resolve_account_cli_version(account)[0])
        cluster_logins=ClusterAccountLogins(cluster_terminal_sessions,cluster_runner.credentials,_oauth_owner_lock,
            _save_remote_login_authorization,_remote_login_admission)
        cluster_runner.logins=cluster_logins
        cluster_bound_logins=ClusterBoundAccountLogins(cluster_terminal_sessions,cluster_runner.credentials,_oauth_owner_lock,
            _save_remote_bound_login_authorization,_remote_login_admission)
        cluster_runner.bound_logins=cluster_bound_logins
        cluster_draft_logins=ClusterDraftLogins(cluster_terminal_sessions,_oauth_owner_lock,
            _save_remote_draft_profile,_record_remote_draft_authorization,
            _DEFAULT_FIVE_HOUR_USAGE_LIMIT_PERCENT,_DEFAULT_SEVEN_DAY_USAGE_LIMIT_PERCENT,profile_lock=_profile_lock,
            prepare_admission=_mark_remote_draft_node_prepare)
        cluster_runner.draft_logins=cluster_draft_logins
        if project_iterations:
            cluster_runner.project_io = ClusterLegacyProjectIO(cluster_runner,project_iterations)
            cluster_runner.project_io.programs=RemoteRunPrograms(cluster_runner.project_io,_oauth_owner_lock)
            cluster_runner.project_io.programs.recover()
            project_iterations.execution_io = cluster_runner.project_io
            cluster_terminal_sessions.run_prepare = cluster_runner.project_io.prepare
        cluster_continues = ClusterContinues(cluster_terminal_sessions, _quota_identity)
    quota_guard.recover()
    if account_runtime and cluster_service:
        quota_guard.remote_api = RemoteApiQuota(cluster_service, account_runtime, _quota_identity)
        cluster_runner.start_recovery(_complete_remote_run_recovery)
        cluster_continues.start_recovery(_complete_remote_continue_recovery)
    if project_iterations and not PROJECTS_AGENT_ENABLED:
        project_iterations.recover(runner.cleanup_quota_run)
    if account_runtime and (PROJECTS_AGENT_ENABLED or WARMUP_PI_ENABLED):
        research = Path(os.environ.get('PROJECTS_RESEARCH_DIR', str(Path(__file__).resolve().parent.parent.parent / 'resources/project-research')))
        catalog = ProjectsCatalog(research, library)
        pi = ProjectsPi()
        if PROJECTS_AGENT_ENABLED:
            terminal = ProjectsTerminal(account_runtime, catalog, _project_execution_settings, _projects_quota_context,
                _projects_quota_release, _projects_credentials, quota_observation=_projects_native_quota)
            terminal = ClusterProjectsTerminal(terminal, cluster_terminal_sessions, _quota_identity)
            verification = ProjectsVerification(catalog, terminal,
                ProjectVerifier(runner.client, BENCH_DATA, HOST_BENCH_DATA, account_runtime.image),
                pi, project_requester_settings.agent_configuration, program=terminal.verify_program)
            projects_service = ProjectsService(BENCH_DATA, get_db, _db_lock, catalog, terminal, _projects_account,
                _projects_admission, project_requester_settings.agent_configuration, verification, pi, _quota_identity,
                owners=pi_owners, view_admission=partial(_projects_admission, snapshot_only=True))
            verification.event = projects_service._event
            verification.accepted = projects_service.accepted_work
            projects_service.recover()
        if WARMUP_PI_ENABLED:
            warmup_terminal = ProjectsTerminal(account_runtime, catalog, _project_execution_settings, _projects_quota_context,
                _projects_quota_release, _projects_credentials, quota_observation=_warmup_projects_native_quota, namespace='warmup')
            warmup_terminal = ClusterProjectsTerminal(warmup_terminal, cluster_terminal_sessions, _quota_identity)
            warmup_verification = ProjectsVerification(catalog, warmup_terminal,
                ProjectVerifier(runner.client, BENCH_DATA, HOST_BENCH_DATA, account_runtime.image),
                pi, project_requester_settings.agent_configuration, program=warmup_terminal.verify_program)
            warmup_pi_service = ProjectsService(BENCH_DATA, get_db, _db_lock, catalog, warmup_terminal, _projects_account,
                _warmup_projects_admission, project_requester_settings.agent_configuration, warmup_verification, pi, _quota_identity,
                owners=pi_owners, namespace='warmup', auto_cycle=True,
                view_admission=partial(_warmup_projects_admission, snapshot_only=True))
            warmup_verification.event = warmup_pi_service._event
            warmup_verification.accepted = warmup_pi_service.accepted_work
            migrate_warmup_configuration(get_db, _db_lock)
            warmup_pi_service.recover()
    # 清掉上次进程残留的 login 容器，避免重启后僵尸容器堆积
    login_manager.cleanup_stale()
    continue_manager.cleanup_stale()
    oauth_refresh_scheduler.cleanup_stale()
    work_controllers = [_account_work_controller(), _account_work_controller(gateway_only=True)]
    for controller in work_controllers:
        controller.start()
    oauth_refresh_scheduler.start()
    if not V3_ENABLED:
        warmup_scheduler.start()
    quota_guard.start()
    if projects_service:
        projects_service.start_scheduler()
    if warmup_pi_service:
        warmup_pi_service.start_scheduler()
    if V3_ENABLED:
        scheduler.recover_window_waits()
        scheduler.recover_active_batches()
    if project_iterations and not PROJECTS_AGENT_ENABLED:
        project_iterations.start()
    if account_runtime and cluster_service:
        cluster_service.start_synchronization(account_runtime, cc2api_client, _quota_identity,
            lambda account: _resolve_account_cli_version(account)[0])
    agy_tasks = [asyncio.create_task(loop()) for loop in (_agy_auth_cleanup_loop, _agy_kernel_reconcile_loop)] if V3_ENABLED else []
    try:
        yield
    finally:
        for controller in work_controllers:
            controller.close()
        for task in agy_tasks:
            task.cancel()
        for task in agy_tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
        if migration_operations:
            migration_operations.close()
        if agy_migrations:
            agy_migrations.close()
        warmup_scheduler.stop()
        if warmup_pi_service:
            warmup_pi_service.close()
        if projects_service:
            projects_service.close()
        if project_iterations:
            project_iterations.stop()
        scheduler.stop_window_waits()
        quota_guard.stop()
        oauth_refresh_scheduler.stop()
        if account_runtime:
            if cluster_terminal_sessions:
                if cluster_runner:
                    if cluster_runner.project_io and cluster_runner.project_io.programs:
                        cluster_runner.project_io.programs.close()
                    cluster_runner.close()
                if cluster_continues:
                    cluster_continues.close()
                cluster_terminal_sessions.close()
            account_runtime.stop()
        if cluster_service:
            cluster_service.close()


app = FastAPI(title="vibecoding-bench", lifespan=lifespan)
app.include_router(system_updates_router(lambda: account_runtime))
app.include_router(projects_router(lambda: projects_service))
app.include_router(warmup_pi_router(lambda: warmup_pi_service))
app.include_router(cluster_router(
    lambda: cluster_service,
    session_secret=lambda: (os.environ.get('V3_INTERNAL_TOKEN') or _SESSION_SECRET).encode(),
    proxy_activity=lambda: task_proxy_activity,
))
app.include_router(stopped_node_router(lambda: cluster_service))
app.include_router(tui_kernel_router(lambda: cluster_service))
app.include_router(migration_router(lambda: migration_operations))
app.include_router(migration_router(lambda: agy_migrations, agy=True))
app.include_router(node_transport_router(lambda: cluster_service.transports if cluster_service else None))
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ===== Cookie-Session 鉴权工具 + 中间件 =====
def _session_signature(payload: str) -> str:
    """v3 会话同时绑定当前管理密码，密码轮换后旧会话立即失效。"""
    key = _SESSION_SECRET + ("\0" + WEBUI_PASS if V3_ENABLED else "")
    return hmac.new(key.encode(), payload.encode(), hashlib.sha256).hexdigest()


def _v3_session_store():
    """打开独立会话登记，仅保存 token 摘要和过期时间。"""
    connection = get_db()
    with connection:
        initialize_session_schema(connection)
    return connection


def _make_session_token(user: str) -> str:
    """
    签发管理会话；v3 增加随机代次和服务端撤销记录。

    :param user: 当前管理用户名
    :return: 不含密码的签名 token
    """
    exp = int(time.time()) + _SESSION_TTL
    payload = f"{user}|{exp}"
    if V3_ENABLED:
        payload += "|" + secrets.token_hex(16)
    sig = _session_signature(payload)
    raw = f"{payload}|{sig}".encode()
    token = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    if V3_ENABLED:
        connection = _v3_session_store()
        try:
            with connection:
                connection.execute("DELETE FROM v3_management_sessions WHERE expires_at<?", (int(time.time()),))
                connection.execute("INSERT INTO v3_management_sessions VALUES(?,?)", (hashlib.sha256(token.encode()).hexdigest(), exp))
        finally:
            connection.close()
    return token


def _verify_session_token(token: str) -> Optional[str]:
    """合法返回用户名,非法/过期返回 None"""
    if not token:
        return None
    try:
        # 补回 base64 padding
        padded = token + "=" * (-len(token) % 4)
        raw = base64.urlsafe_b64decode(padded).decode("utf-8")
        parts = raw.split("|")
        if len(parts) != (4 if V3_ENABLED else 3):
            return None
        user, exp_str, sig = parts[0], parts[1], parts[-1]
        if int(exp_str) < int(time.time()):
            return None
        expected = _session_signature("|".join(parts[:-1]))
        if not secrets.compare_digest(sig, expected):
            return None
        # 用户名必须仍有效；v3 签名还绑定当前密码，轮换密码即撤销旧签名。
        if not secrets.compare_digest(user, WEBUI_USER):
            return None
        if V3_ENABLED:
            connection = get_db()
            try:
                record = connection.execute("SELECT expires_at FROM v3_management_sessions WHERE token_hash=?",
                    (hashlib.sha256(token.encode()).hexdigest(),)).fetchone()
                if not record or record["expires_at"] != int(exp_str):
                    return None
            finally:
                connection.close()
        return user
    except Exception:
        return None


app.add_middleware(SystemUpdateAdmissionMiddleware, runtime_provider=lambda: account_runtime)


@app.middleware("http")
async def session_auth_middleware(request, call_next):
    """
    Cookie-Session 鉴权中间件。
    - WEBUI_USER/PASS 未设 → 完全旁路
    - 鉴权范围:仅 /api/*,且豁免 /api/auth/*(login/logout/me 必须可达)
    - 非 API 路径(静态 HTML/CSS/JS)放行 —— 否则首次访问连登录页都看不到
    - WebSocket(starlette scope=websocket)不经此中间件,由路由 sid 间接保护
    """
    if V3_ENABLED:
        expected = os.environ.get("V3_INTERNAL_TOKEN", "")
        actual = (request.headers.get('x-v3-relay-token', '') if request.url.path.startswith('/cluster-transports/v2/')
            else request.headers.get("authorization", "").removeprefix("Bearer "))
        if len(expected) < 32 or not secrets.compare_digest(actual, expected):
            return JSONResponse(status_code=401, content={"detail": "内部服务鉴权失败"})
        if request.url.path == "/api/auth/login":
            return JSONResponse(status_code=403, content={"detail": "请从统一后台登录"})
        return await call_next(request)
    if not _AUTH_ENABLED:
        return await call_next(request)
    path = request.url.path
    if not path.startswith("/api/") or path.startswith("/api/auth/"):
        return await call_next(request)
    token = request.cookies.get(_SESSION_COOKIE, "")
    if not _verify_session_token(token):
        return JSONResponse(status_code=401, content={"detail": "auth required"})
    return await call_next(request)


class AuthIn(BaseModel):
    user: str
    pwd: str


class RuntimeModelIn(BaseModel):
    """
    WebUI 保存普通 / 批量 run 默认模型的请求体。

    :param default_model: 模型名；空值表示清除页面覆盖并回退到 `.env`
    """

    default_model: Optional[str] = None


class ProjectRequesterIn(BaseModel):
    """保存一个外接需求方服务及多个可用模型。

    :param base_url: OpenAI 兼容 HTTPS 根地址。
    :param models: 按优先级排列的主用与备用模型。
    :param api_key: 可选新密钥；留空沿用服务端当前密钥。
    :param compaction_threshold_tokens: Pi 摘要压缩阈值；省略时沿用原设置。
    """

    model_config = ConfigDict(extra='forbid')
    base_url: StrictStr
    models: list[StrictStr]
    api_key: StrictStr | None = None
    compaction_threshold_tokens: StrictInt | None = None


class RuntimeEffortIn(BaseModel):
    """
    WebUI 保存普通 / 批量 run 思考预算的请求体。

    :param effort_level: 思考预算枚举；空值表示清除页面覆盖并回退到 `.env`
    """

    effort_level: Optional[str] = None


class ClaudeCodeVersionIn(BaseModel):
    """
    WebUI 保存 Claude Code CLI 版本的请求体。

    :param claude_code_version: 版本号；空值表示清除页面覆盖并回退到 `.env`
    """

    claude_code_version: Optional[str] = None


@app.post("/api/auth/login")
def auth_login(body: AuthIn, response: Response):
    """校验账密 → 签发 session cookie(7 天)。auth 未启用时 400。"""
    if not _AUTH_ENABLED:
        raise HTTPException(400, "auth not configured on server")
    u_ok = secrets.compare_digest(body.user, WEBUI_USER)
    p_ok = secrets.compare_digest(body.pwd, WEBUI_PASS)
    if not (u_ok and p_ok):
        # 故意不细分用户名/密码错(防爆破做用户名枚举)
        raise HTTPException(401, "invalid credentials")
    token = _make_session_token(body.user)
    response.set_cookie(
        _SESSION_COOKIE,
        token,
        max_age=_SESSION_TTL,
        httponly=True,
        samesite="lax",
        # Secure 在 HTTPS 部署时应开;HTTP 部署强制开会让浏览器丢弃 cookie
        secure=False,
    )
    return {"ok": True, "user": body.user}


@app.post("/api/auth/logout")
def auth_logout(request: Request, response: Response):
    """撤销 v3 会话并清除 Cookie；旧版继续只清除 Cookie。

    :param request: 含待撤销会话的请求
    :param response: 写入清除 Cookie 的响应
    :return: 幂等退出结果
    """
    if V3_ENABLED:
        connection = _v3_session_store()
        try:
            with connection:
                connection.execute("DELETE FROM v3_management_sessions WHERE token_hash=?",
                    (hashlib.sha256(request.cookies.get(_SESSION_COOKIE, "").encode()).hexdigest(),))
        finally:
            connection.close()
    response.delete_cookie(_SESSION_COOKIE, path="/runtime" if V3_ENABLED else "/")
    return {"ok": True}


@app.get("/api/auth/me")
def auth_me(request: Request):
    """
    返回当前鉴权状态。前端启动时调一次决定要不要弹登录框。
    - auth 未启用: {authenticated: true, user: null, auth_required: false}
    - 已登录:     {authenticated: true, user: "<name>", auth_required: true}
    - 未登录:     401
    """
    if not _AUTH_ENABLED:
        return {"authenticated": True, "user": None, "auth_required": False}
    token = request.cookies.get(_SESSION_COOKIE, "")
    user = _verify_session_token(token)
    if not user:
        raise HTTPException(401, "not authenticated")
    return {"authenticated": True, "user": user, "auth_required": True}


# ---------- settings ----------
def runtime_model_response() -> dict:
    """
    组装普通 / 批量 run 默认模型设置响应。

    :return: 页面覆盖值、环境兜底值和当前生效值
    """
    try:
        configured_model = get_runtime_model_setting()
    except ValueError as e:
        raise HTTPException(500, str(e))
    return {
        "configured_model": configured_model,
        "env_default_model": CLAUDE_DEFAULT_MODEL,
        "effective_model": configured_model or CLAUDE_DEFAULT_MODEL,
    }


def runtime_effort_response() -> dict:
    """
    组装普通 / 批量 run 思考预算设置响应。

    :return: 页面覆盖值、环境兜底值、当前生效值和允许枚举
    """
    try:
        configured_effort = get_runtime_effort_setting()
    except ValueError as e:
        raise HTTPException(500, str(e))
    return {
        "configured_effort": configured_effort,
        "env_default_effort": CLAUDE_CODE_EFFORT_LEVEL,
        "effective_effort": configured_effort or CLAUDE_CODE_EFFORT_LEVEL,
        "allowed_efforts": list(_CLAUDE_EFFORT_LEVELS),
    }


def claude_code_version_response() -> dict:
    """
    组装 Claude Code CLI 版本设置响应。

    :return: 页面覆盖值、环境兜底值和当前生效值
    """
    try:
        configured_version = get_runtime_claude_code_version_setting()
    except ValueError as e:
        raise HTTPException(500, str(e))
    return {
        "configured_version": configured_version,
        "env_default_version": CLAUDE_CODE_VERSION,
        "effective_version": configured_version or CLAUDE_CODE_VERSION,
    }


@app.get("/api/settings/runtime-model")
def get_runtime_model():
    """
    返回普通 / 批量 run 当前默认模型设置。

    :return: 页面覆盖值、环境兜底值和当前生效值
    """
    return runtime_model_response()


@app.exception_handler(RequestValidationError)
async def safe_request_validation(request: Request, error: RequestValidationError):
    """配置校验错误不回显用户输入的密钥，其它接口沿用默认处理。

    :param request: 当前 HTTP 请求。
    :param error: Pydantic 请求校验错误。
    :return: 不包含秘密输入的错误响应。
    """
    if request.url.path == '/api/settings/project-requester':
        return JSONResponse(status_code=422, content={'detail': '外接需求方配置字段类型不合法'})
    return await request_validation_exception_handler(request, error)


@app.get('/api/settings/project-requester')
def get_project_requester():
    """读取需求方服务配置，密钥只返回是否已配置。

    :return: 配置来源、地址、模型优先级和就绪状态。
    """
    if project_requester_settings is None:
        raise HTTPException(503, '需求方配置服务尚未就绪')
    return project_requester_settings.public()


@app.put('/api/settings/project-requester')
def update_project_requester(body: ProjectRequesterIn):
    """动态保存需求方配置，后续请求使用新客户端。

    :param body: 一个服务地址、多个模型和可选新密钥。
    :return: 保存后的脱敏配置。
    """
    if project_requester_settings is None:
        raise HTTPException(503, '需求方配置服务尚未就绪')
    try:
        with project_requester_settings.lock:
            client = project_requester_settings.save(body.base_url, body.models, body.api_key,
                compaction_threshold_tokens=body.compaction_threshold_tokens)
            if project_iterations:
                project_iterations.dialogue = client
            return project_requester_settings.public()
    except ValueError:
        raise HTTPException(400, '需求方配置无效，请检查 HTTPS 地址、密钥、1～8 个不重复的模型及 10000～900000 token 的压缩阈值') from None
    except OSError:
        raise HTTPException(500, '需求方配置未能保存，现有配置继续生效') from None


@app.delete('/api/settings/project-requester')
def reset_project_requester():
    """清除页面覆盖，恢复服务端环境配置。

    :return: 恢复后的脱敏配置。
    """
    if project_requester_settings is None:
        raise HTTPException(503, '需求方配置服务尚未就绪')
    try:
        with project_requester_settings.lock:
            client = project_requester_settings.reset()
            if project_iterations:
                project_iterations.dialogue = client
            return project_requester_settings.public()
    except OSError:
        raise HTTPException(500, '需求方配置未能恢复，现有配置继续生效') from None


@app.put("/api/settings/runtime-model")
def update_runtime_model(body: RuntimeModelIn):
    """
    保存普通 / 批量 run 默认模型覆盖值；空值表示回退到 `.env`。

    :param body: 默认模型设置请求体
    :return: 保存后的当前模型设置
    """
    save_runtime_model_setting(body.default_model)
    return runtime_model_response()


@app.get("/api/settings/runtime-effort")
def get_runtime_effort():
    """
    返回普通 / 批量 run 当前思考预算设置。

    :return: 页面覆盖值、环境兜底值、当前生效值和允许枚举
    """
    return runtime_effort_response()


@app.put("/api/settings/runtime-effort")
def update_runtime_effort(body: RuntimeEffortIn):
    """
    保存普通 / 批量 run 思考预算覆盖值；空值表示回退到 `.env`。

    :param body: 思考预算设置请求体
    :return: 保存后的当前思考预算设置
    """
    save_runtime_effort_setting(body.effort_level)
    return runtime_effort_response()


@app.get("/api/settings/claude-code-version")
def get_claude_code_version():
    """
    返回新 worker 当前使用的 Claude Code CLI 版本设置。

    :return: 页面覆盖值、环境兜底值和当前生效值
    """
    return claude_code_version_response()


@app.put("/api/settings/claude-code-version")
def update_claude_code_version(body: ClaudeCodeVersionIn):
    """
    保存 Claude Code CLI 版本覆盖值；空值表示回退到 `.env`。

    :param body: Claude Code 版本设置请求体
    :return: 保存后的当前版本设置
    """
    save_runtime_claude_code_version_setting(body.claude_code_version)
    return claude_code_version_response()


# ---------- accounts ----------
class AccountIn(BaseModel):
    """账号创建请求体，包含兼容旧字段名的上游代理配置。"""

    name: str
    timezone: Optional[str] = None
    upstream_proxy_scheme: Optional[str] = None
    upstream_socks5_host: Optional[str] = None
    upstream_socks5_port: Optional[int] = None
    upstream_socks5_user: Optional[str] = None
    upstream_socks5_pass: Optional[str] = None
    enabled: bool = True


class AccountCliSettingsIn(BaseModel):
    """账号 CLI 设置增量请求，省略字段保持不变。

    :param display_name: 可编辑的显示名称，null 恢复原账号标识。
    :param claude_code_version: 精确版本，null 表示继承全局。
    :param projects_capture_enabled: 当前账号在项目迭代空间的抓包开关。
    :param warmup_capture_enabled: 当前账号在养号迭代空间的抓包开关。
    """

    model_config = ConfigDict(extra="forbid")
    display_name: Optional[StrictStr] = None
    claude_code_version: Optional[StrictStr] = None
    projects_capture_enabled: StrictBool = False
    warmup_capture_enabled: StrictBool = False


@app.get("/api/accounts/{aid}/cli-settings")
def get_account_cli_settings(aid: int) -> dict:
    """读取账号版本和抓包设置，不启动任何执行。

    :param aid: 账号标识。
    :return: 权威配置和当前有效版本来源。
    """
    connection = get_db()
    try:
        row = connection.execute("SELECT a.*, s.value AS display_name FROM accounts a LEFT JOIN app_settings s "
            "ON s.key='account_display_name:' || a.id WHERE a.id=? AND a.deleted_at IS NULL", (aid,)).fetchone()
    finally:
        connection.close()
    if row is None:
        raise HTTPException(404, "账号不存在")
    return _account_cli_settings(dict(row))


@app.put("/api/accounts/{aid}/cli-settings")
def update_account_cli_settings(aid: int, body: AccountCliSettingsIn) -> dict:
    """仅保存显式提交的设置，当前执行及已有快照保持原值。

    :param aid: 账号标识。
    :param body: 显示名称、版本与两个空间开关的增量配置。
    :return: 保存后的权威配置及有效版本来源。
    """
    values = body.model_dump(exclude_unset=True)
    rename = "display_name" in values
    display_name = values.pop("display_name", None)
    if display_name is not None:
        display_name = display_name.strip()
        if not display_name or len(display_name) > 128 or any(ord(char) < 32 or ord(char) == 127 for char in display_name):
            raise HTTPException(400, "名称须为1～128个字符，且不包含控制字符")
    if "claude_code_version" in values:
        try:
            values["claude_code_version"] = _normalize_claude_code_version(values["claude_code_version"], "claude_code_version")
        except ValueError as error:
            raise HTTPException(400, str(error)) from None
    with _db_lock:
        connection = get_db()
        try:
            with connection:
                row = connection.execute("SELECT a.*, s.value AS display_name FROM accounts a LEFT JOIN app_settings s "
                    "ON s.key='account_display_name:' || a.id WHERE a.id=? AND a.deleted_at IS NULL", (aid,)).fetchone()
                if row is None:
                    raise HTTPException(404, "账号不存在")
                if values:
                    columns = ", ".join(key + "=?" for key in values)
                    connection.execute(f"UPDATE accounts SET {columns} WHERE id=?", (*values.values(), aid))
                account = dict(row)
                account.update(values)
                if rename:
                    # name 参与既有路径与锁归属，显示名称独立持久化，禁止随重命名移动身份。
                    key = f"account_display_name:{aid}"
                    if display_name is None or display_name == account["name"]:
                        connection.execute("DELETE FROM app_settings WHERE key=?", (key,))
                    else:
                        connection.execute("INSERT INTO app_settings(key,value,updated_at) VALUES(?,?,julianday('now')) "
                            "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at", (key, display_name))
                    account["display_name"] = display_name
        finally:
            connection.close()
    return _account_cli_settings(account)


class RunWindowIntervalIn(BaseModel):
    """单个账号当地时间段，跨午夜由开始星期归属。"""

    model_config = ConfigDict(extra="forbid")
    start: StrictStr
    end: StrictStr


class RunWindowConfigIn(BaseModel):
    """账号运行窗口配置；时区沿用固化环境，不接受单独覆盖。"""

    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool
    days: list[StrictInt]
    intervals: list[RunWindowIntervalIn]


@app.get("/api/accounts/{aid}/run-window")
def get_account_run_window(aid: int) -> dict:
    """返回账号当地时钟及运行时段，不唤醒环境或申请执行许可。

    :param aid: bench 账号标识。
    :return: 公开运行窗口摘要。
    """
    connection = get_db()
    try:
        row = connection.execute("SELECT * FROM accounts WHERE id=? AND deleted_at IS NULL", (aid,)).fetchone()
    finally:
        connection.close()
    if row is None:
        raise HTTPException(404, "账号不存在")
    return _account_run_window(dict(row), public=True)


@app.put("/api/accounts/{aid}/run-window")
def update_account_run_window(aid: int, body: RunWindowConfigIn) -> dict:
    """保存 v3 账号当地时段，仅约束后续执行，不打断当前整轮。

    :param aid: bench 账号标识。
    :param body: 开关、星期及当地时间区间。
    :return: 保存成功及当前公开窗口摘要。
    """
    if not account_runtime:
        raise HTTPException(409, "运行时段配置仅适用于 v3 固定账号环境")
    try:
        configuration = normalize_run_window({"schema": 1, **body.model_dump()})
    except ValueError as error:
        raise HTTPException(400, str(error)) from None
    connection = get_db()
    try:
        row = connection.execute("SELECT * FROM accounts WHERE id=? AND deleted_at IS NULL", (aid,)).fetchone()
    finally:
        connection.close()
    if row is None:
        raise HTTPException(404, "账号不存在")
    with _oauth_owner_lock(row["name"]):
        with _db_lock:
            connection = get_db()
            try:
                with connection:
                    current = connection.execute("SELECT * FROM accounts WHERE id=? AND deleted_at IS NULL", (aid,)).fetchone()
                    if current is None:
                        raise HTTPException(404, "账号不存在")
                    saved = json.dumps(configuration, separators=(",", ":"))
                    connection.execute("UPDATE accounts SET run_window_json=? WHERE id=?", (saved, aid))
                    account = {**dict(current), "run_window_json": saved}
            finally:
                connection.close()
    return {"ok": True, "run_window": _account_run_window(account, public=True)}


class WarmupConfigIn(BaseModel):
    """账号 cc2api 绑定、养号间隔与普通任务/养号共用额度阈值。

    :param cc2api_account_id: 可选网关账号；省略或 null 表示保留当前绑定
    :param enabled: 是否启用养号
    :param interval_min_hours: 最小随机间隔小时数
    :param interval_max_hours: 最大随机间隔小时数
    :param warmup_quota_5h_limit_percent: 兼容字段名；5h 已用整数阈值，null 关闭，省略保留
    :param warmup_quota_7d_limit_percent: 兼容字段名；7d 已用整数阈值，null 关闭，省略保留
    """

    cc2api_account_id: Optional[StrictInt] = None
    enabled: bool = False
    interval_min_hours: int = 3
    interval_max_hours: int = 5
    warmup_quota_5h_limit_percent: Optional[StrictInt] = None
    warmup_quota_7d_limit_percent: Optional[StrictInt] = None


class WarmupProjectsResumeIn(BaseModel):
    """恢复原工程时仅按明确请求调整独立养号计划。

    :param enable_schedule: 省略保留原计划，显式布尔值才改变开关。
    """
    enable_schedule: StrictBool | None = None
    model_config = ConfigDict(extra='forbid')


def _oauth_owner_transition_blocker(account: dict, login_sid: Optional[str] = None, *, refresh_operation_id: Optional[str] = None) -> Optional[str]:
    """
    查找会让 AT/RT 所有权切换不安全的活跃工作。

    :param account: accounts 表行
    :param login_sid: 提交时允许的当前登录会话；其他登录仍阻塞
    :param refresh_operation_id: 已由具体登录协调器核对实际停止的原RT父操作。
    :return: 阻塞原因；账号空闲时返回 None
    """
    owner = pi_owners.owner(int(account['id'])) if pi_owners else None
    connection = get_db()
    try:
        pending = connection.execute('SELECT value FROM app_settings WHERE key=?',
            (f"account_work_control:{account['id']}",)).fetchone()
        if pending and json.loads(pending['value'])['phase'] in ('pending', 'draining', 'reconcile'):
            return '账号整体启停仍待核对，请先完成原控制操作'
    finally:
        connection.close()
    if owner:
        return f"账号正在由 {owner['kind']} Pi 指挥（代次 {owner['generation']}）"
    if cluster_runner and cluster_runner.project_io and cluster_runner.project_io.programs:
        try:
            if cluster_runner.project_io.programs.active(account['id']):
                return '账号存在未收口的节点独立程序，请先停止原验收'
        except (OSError,ValueError):
            return '账号节点独立程序记录需要核对'
    conn = get_db()
    try:
        active_run = conn.execute(
            "SELECT id, status FROM runs WHERE account_id=? "
            "AND status IN ('queued','running','stopping','quota_wait') ORDER BY created_at LIMIT 1",
            (account["id"],),
        ).fetchone()
        remote = None
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='node_executions'").fetchone():
            remote = conn.execute("SELECT source,phase FROM node_executions WHERE account_id=? "
                "AND phase<>'closed' AND source<>? AND operation_id<>? ORDER BY created_at LIMIT 1",
                (account['id'], 'login:' + login_sid if login_sid else '', refresh_operation_id or '')).fetchone()
    finally:
        conn.close()
    if active_run:
        return f"run {active_run['id']} 当前为 {active_run['status']}"
    if remote:
        return '账号存在未收口的节点执行，需先核对原作业'
    if continue_manager and continue_manager.has_active_account(int(account["id"])):
        return "账号存在活跃的继续对话会话"
    if login_manager and login_manager.has_active_name(str(account["name"])):
        own_login = login_manager.get(login_sid) if login_sid else None
        if not own_login or own_login.name != account["name"]:
            with login_manager._lock:
                reserved=bool(login_sid and login_manager._name_locks.get(account['name'])==login_sid)
            if not reserved:
                return "账号存在活跃的登录或重授权会话"
    return None


def _remote_login_admission(account: dict, sid: str, refresh_scope: ExecutionScope | None) -> None:
    """沿原业务活动门禁检查明确登录，原RT父来源由协调器先核对。

    :param account: 当前独立账号。
    :param sid: 原登录标识。
    :param refresh_scope: 已确认原Node实际停止的RT维护。
    :return: None；其它活动继续阻塞。
    """
    blocker=_oauth_owner_transition_blocker(account,sid,
        refresh_operation_id=refresh_scope.operation_id if refresh_scope else None)
    if blocker:
        raise ValueError('账号仍有活动工作：'+blocker)


def _save_remote_login_authorization(account: dict, snapshot: dict, version: str) -> None:
    """在原owner锁内保存Node新授权镜像、来源证明和原独立登录状态。

    :param account: 原已有独立账号。
    :param snapshot: 已核对Scope和摘要的受信Node快照。
    :param version: 本次实际冻结CLI版本。
    :return: None；任一阶段失败继续保留节点材料和中央维护。
    """
    if credential_ownership is None:
        raise ValueError('原凭据所有权服务尚未就绪')
    profile=PROFILES_DIR/account['name']
    identity=snapshot['identity']
    with _profile_lock(account['name']):
        try:
            top=json.loads((profile/'.claude.json').read_text(encoding='utf-8'))
        except (OSError,ValueError):
            raise ValueError('原管理镜像身份文件需要核对') from None
        if not isinstance(top,dict):
            raise ValueError('原管理镜像身份文件需要核对')
        _sync_cc2api_credentials_to_profile_locked(account['name'],snapshot['material'])
        tiers={target:snapshot['material'][source] for source,target in
            (('subscription_type','subscriptionType'),('rate_limit_tier','rateLimitTier'))
            if snapshot['material'].get(source) is not None}
        if tiers:
            credentials=json.loads((profile/'.credentials.json').read_text(encoding='utf-8'))
            credentials['claudeAiOauth'].update(tiers)
            atomic_json(profile/'.credentials.json',credentials)
            _make_worker_owned(profile/'.credentials.json')
        top['oauthAccount']={'emailAddress':identity['email'],'accountUuid':identity['account_uuid']}
        if identity.get('organization_uuid') is not None:
            top['oauthAccount']['organizationUuid']=identity['organization_uuid']
        if identity.get('user_id') is not None:
            top['userID']=identity['user_id']
        else:
            top.pop('userID',None)
        atomic_json(profile/'.claude.json',top)
        _make_worker_owned(profile/'.claude.json')
    # 原只读设备核验自行取得profile锁；在此先释放不可重入的短文件锁。
    credential_ownership.record_local_authorization(account['id'],version)
    with _db_lock:
        connection=get_db()
        try:
            with connection:
                row=connection.execute('SELECT * FROM accounts WHERE id=?',(account['id'],)).fetchone()
                if (row is None or row['name']!=account['name'] or row['cc2api_account_id'] is not None
                        or row['deleted_at'] is not None):
                    raise ValueError('原登录账号归属已经变化')
                connection.execute('DELETE FROM account_quota_states WHERE account_id=?',(account['id'],))
                connection.execute('DELETE FROM quota_observation_cursors WHERE account_id=?',(account['id'],))
                connection.execute('UPDATE accounts SET enabled=1 WHERE id=?',(account['id'],))
        finally:
            connection.close()


def _save_remote_draft_profile(name: str, documents: dict) -> None:
    """在原profile锁内镜像已核对的完整草稿授权，未知配置字段完整保留。

    :param name: 原冻结名称。
    :param documents: 具体草稿协调器已验证的固定文件集合。
    :return: None；文件失败保留中央提交记录及Node授权。
    """
    if cluster_draft_logins is None or account_runtime is None:
        raise ValueError('原节点草稿服务尚未就绪')
    connection=get_db()
    try:
        environment=connection.execute('SELECT * FROM account_environments WHERE name=?',(name,)).fetchone()
    finally:
        connection.close()
    if environment is None:
        raise ValueError('原节点草稿环境需要核对')
    row=_remote_draft_record(dict(environment))
    if row is None:
        raise ValueError('原节点草稿范围需要核对')
    cluster_draft_logins.ledger.admit(row['operation_id'])
    allowed={'.claude.json','.claude/.credentials.json','.claude/settings.json'}
    if set(documents)-allowed or not {'.claude.json','.claude/.credentials.json'}<=set(documents):
        raise ValueError('原节点草稿授权文件尚未完整')
    AccountRuntime._local_oauth(documents['.claude/.credentials.json'])
    with _profile_lock(name):
        profile=PROFILES_DIR/name
        drafts=_login_drafts()
        drafts._safe_tree(profile,PROFILES_DIR)
        drafts.save(dict(environment),phase='submitting')
        for source,target in (('.claude.json','.claude.json'),('.claude/.credentials.json','.credentials.json'),
                ('.claude/settings.json','settings.json')):
            if source in documents:
                atomic_json(profile/target,documents[source])
                _make_worker_owned(profile/target)
        _make_worker_owned(profile)


def _record_remote_draft_authorization(account_id: int, version: str) -> None:
    """按原Owner当前Node资料登记首次独立授权。:param account_id: 真实账号。:param version: 原版本。:return: None。"""
    if credential_ownership is None:
        raise ValueError('原凭据所有权服务尚未就绪')
    credential_ownership.record_local_authorization(account_id,version)


def _save_remote_bound_login_authorization(account: dict, snapshot: dict, version: str) -> None:
    """镜像原Gateway当前凭据，绑定账号继续保持原设备、策略与额度。

    :param account: 原绑定账号。
    :param snapshot: 协调器核验的权威快照及本次身份。
    :param version: 本次冻结CLI版本。
    :return: None；文件发布失败保留原登录维护。
    """
    scope=ExecutionScope.model_validate(snapshot['scope'])
    if (scope.account_id!=account['id'] or scope.gateway_account_id!=account.get('cc2api_account_id')
            or scope.gateway_account_id is None or snapshot['version']!=version):
        raise ValueError('原绑定新授权的镜像来源已经变化')
    profile=PROFILES_DIR/account['name']
    identity=snapshot['identity']
    with _profile_lock(account['name']):
        try:
            top=json.loads((profile/'.claude.json').read_text(encoding='utf-8'))
        except (OSError,ValueError):
            raise ValueError('原管理镜像身份文件需要核对') from None
        if not isinstance(top,dict) or top.get('userID')!=identity['user_id']:
            raise ValueError('原绑定设备与新授权身份不一致')
        oauth=top.get('oauthAccount')
        if not isinstance(oauth,dict):
            raise ValueError('原绑定账号身份文件需要核对')
        _sync_cc2api_credentials_to_profile_locked(account['name'],snapshot['material'])
        oauth.update(emailAddress=identity['email'],accountUuid=identity['account_uuid'])
        if identity.get('organization_uuid') is not None:
            oauth['organizationUuid']=identity['organization_uuid']
        atomic_json(profile/'.claude.json',top)
        _make_worker_owned(profile/'.claude.json')


def _require_oauth_owner_transition_idle(account: dict) -> None:
    """
    要求账号在 cc2api 绑定所有权切换前没有活跃 worker。

    :param account: accounts 表行
    :return: None
    """
    blocker = _oauth_owner_transition_blocker(account)
    if blocker:
        raise HTTPException(409, f"账号凭据所有权暂不能切换：{blocker}，请先停止并收口")


def _account_owner_transition(account, target_id, *, handoff_credentials=True, record=None):
    """按原人工归属选择凭据交接的实际执行位置。"""
    if cluster_service and cluster_service.store.assignment(account['id'])['kind']=='ssh':
        if cluster_runner is None or cluster_runner.owners is None:
            raise ValueError('所属节点凭据交接服务尚未就绪')
        return cluster_runner.owners.transition(account,target_id,handoff_credentials=handoff_credentials,record=record)
    return account_runtime.owner_transition(account,target_id,handoff_credentials=handoff_credentials)


def _sync_owner_credentials(account):
    """原owner锁内向实际所有者发布已镜像的当前凭据。"""
    if cluster_service and cluster_service.store.assignment(account['id'])['kind']=='ssh':
        with _account_owner_transition(account,account['cc2api_account_id']):
            pass
        return
    account_runtime.sync_credentials(account_runtime._row(account['name'],account['id']),account)


@contextmanager
def _runtime_owner_transition(account: dict, target_id: Optional[int], needed: bool = True,
    *, handoff_credentials: bool = True):
    """在所有权事务期间协调固定环境和两端 API 门禁。

    :param account: 修改前账号
    :param target_id: 修改后绑定，None 表示解绑或删除
    :param needed: 是否实际修改所有权
    :param handoff_credentials: 显式删除本地账号时不发布运行凭据
    :return: 持有相应门禁的上下文
    """
    if not account_runtime or not needed:
        yield
        return
    try:
        with _profile_lock(account["name"]):
            with _account_owner_transition(account, target_id, handoff_credentials=handoff_credentials):
                yield
    except (ValueError, ConnectionError) as exc:
        raise HTTPException(409, _redact_cc2api_error(exc))


def _require_cc2api_binding_available(
    bench_account_id: int,
    cc2api_account_id: int,
) -> None:
    """
    要求 cc2api 账号尚未绑定到其他可见 bench 账号。

    :param bench_account_id: 当前 bench accounts.id
    :param cc2api_account_id: 待绑定的 cc2api 账号 ID
    :return: None
    """
    conn = get_db()
    try:
        bound = conn.execute(
            "SELECT id FROM accounts WHERE cc2api_account_id=? AND id!=? "
            "AND deleted_at IS NULL LIMIT 1",
            (cc2api_account_id, bench_account_id),
        ).fetchone()
    finally:
        conn.close()
    if bound:
        raise HTTPException(409, "该 cc2api 账号已绑定其他 bench 账号")


def _guard_remote_draft_name(name: str) -> None:
    """在原名称锁内保护节点草稿与尾段标记，创建和新登录共用同一边界。"""
    connection=get_db()
    try:
        table=connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='node_login_drafts'").fetchone()
        pending=(connection.execute("SELECT 1 FROM node_login_drafts d JOIN account_environments e ON e.environment_id=d.environment_id "
            "WHERE e.name=? AND (d.phase<>'closed' OR d.saved_account_id IS NULL)",(name,)).fetchone() if table else None)
    finally:
        connection.close()
    if pending:
        raise ValueError('该名称属于节点登录草稿，请继续原登录并提交保存')
    if account_runtime and login_manager and (BENCH_DATA/'login-drafts').exists():
        drafts=_login_drafts()
        if any(row['name']==name and drafts.record(row).get('node_id') is not None for row in drafts.rows()):
            raise ValueError('原节点登录草稿仍在保存或清理，请先收口原操作')


@app.post("/api/accounts")
def create_account(body: AccountIn):
    """在原名称锁内保护节点草稿，只通过完整登录提交创建其正式账号。

    :param body: 原账号导入配置。
    :return: 原导入结果；节点草稿继续使用独立提交入口。
    """
    with _oauth_owner_lock(body.name):
        try:
            _guard_remote_draft_name(body.name)
        except (ValueError,OSError,TypeError):
            raise HTTPException(409,'原登录草稿归属需要核对，请先继续或收口原操作') from None
        return _create_account_locked(body)


def _create_account_locked(body: AccountIn):
    """创建已有 profile 对应的账号记录并初始化工程额度闸线。

    :param body: 账号名、代理配置、时区及启用状态。
    :return: 账号标识及可选的软删除恢复标记。
    """
    pp = PROFILES_DIR / body.name
    if not pp.exists() or not any(pp.iterdir()):
        raise HTTPException(
            400,
            f"profile empty or missing: {pp}. "
            f"Run scripts/init-account.sh {body.name} first.",
        )
    try:
        proxy_scheme = _normalize_upstream_proxy_scheme(body.upstream_proxy_scheme)
        timezone = _normalize_account_timezone(body.timezone)
    except ValueError as e:
        raise HTTPException(400, str(e))
    with _db_lock:
        conn = get_db()
        try:
            with conn:
                soft_deleted_row = conn.execute(
                    "SELECT id FROM accounts WHERE name=? AND deleted_at IS NOT NULL",
                    (body.name,),
                ).fetchone()
                if soft_deleted_row:
                    account_id = _restore_deleted_account(
                        conn,
                        int(soft_deleted_row["id"]),
                        body.name,
                        proxy_scheme,
                        body.upstream_socks5_host,
                        body.upstream_socks5_port,
                        body.upstream_socks5_user,
                        body.upstream_socks5_pass,
                        timezone,
                        int(body.enabled),
                    )
                    return {"id": account_id, "restored": True}
                restored_account_id = _infer_deleted_account_id(conn, body.name)
                columns = (
                    "id, name, profile_path, upstream_proxy_scheme, "
                    "upstream_socks5_host, upstream_socks5_port, "
                    "upstream_socks5_user, upstream_socks5_pass, timezone, enabled, "
                    "warmup_quota_5h_limit_percent, warmup_quota_7d_limit_percent"
                ) if restored_account_id is not None else (
                    "name, profile_path, upstream_proxy_scheme, "
                    "upstream_socks5_host, upstream_socks5_port, "
                    "upstream_socks5_user, upstream_socks5_pass, timezone, enabled, "
                    "warmup_quota_5h_limit_percent, warmup_quota_7d_limit_percent"
                )
                values_sql = "(?,?,?,?,?,?,?,?,?,?,?,?)" if restored_account_id is not None else "(?,?,?,?,?,?,?,?,?,?,?)"
                base_values = (
                    body.name,
                    f"profiles/{body.name}",
                    proxy_scheme,
                    body.upstream_socks5_host,
                    body.upstream_socks5_port,
                    body.upstream_socks5_user,
                    body.upstream_socks5_pass,
                    timezone,
                    int(body.enabled),
                    _DEFAULT_FIVE_HOUR_USAGE_LIMIT_PERCENT,
                    _DEFAULT_SEVEN_DAY_USAGE_LIMIT_PERCENT,
                )
                values = ((restored_account_id,) + base_values) if restored_account_id is not None else base_values
                cur = conn.execute(
                    f"INSERT INTO accounts({columns}) VALUES{values_sql}",
                    values,
                )
                return {"id": restored_account_id if restored_account_id is not None else cur.lastrowid}
        except sqlite3.IntegrityError as e:
            raise HTTPException(400, f"account exists: {e}")
        finally:
            conn.close()


task_proxy_activity = TaskProxyActivity()


class TaskProxySelectionIn(BaseModel):
    """仅由受信任桥提供的比较版本与连接。"""
    model_config = ConfigDict(extra='forbid')
    selection_revision: StrictStr
    connection: StrictStr
    operation_id: StrictStr


@app.get("/api/accounts/{aid}/proxy-selection")
def get_task_proxy_selection(aid: int):
    """返回受信任桥使用的选择快照，桥负责公开字段投影。@param aid 任务ID。@return 私有内部快照。"""
    if not V3_ENABLED:
        raise HTTPException(404)
    try:
        return task_proxy_snapshot(read_proxy_account(get_db, aid), cc2api_client._request, os.environ.get('V3_INTERNAL_TOKEN', ''))
    except LookupError:
        raise HTTPException(404, '任务账号已不可用') from None
    except (ValueError, ConnectionError, OSError, RuntimeError):
        raise HTTPException(503, '代理配置暂不可读取，请稍后重试') from None


@app.put("/api/accounts/{aid}/proxy-selection")
def put_task_proxy_selection(aid: int, body: TaskProxySelectionIn):
    """沿原维护锁保存桥解析后的代理选择。@param aid 任务ID。@param body 私有选择。@return 内部快照。"""
    if not V3_ENABLED or not account_runtime or not login_manager:
        raise HTTPException(503, '代理配置服务尚未就绪')
    try:
        with UPDATE_GATE.admission('task-proxy-selection'), task_proxy_activity.track(body.operation_id):
            def authorize(account):
                """在身份锁内领取已登记的切线。@param account 当前账号。@return 操作ID。"""
                result = cc2api_client._request('POST', f'/admin/runtime/task-proxy-operations/{body.operation_id}/claim',
                    {'account_id': aid, 'gateway_account_id': account.get('cc2api_account_id'),
                     'selection_revision': body.selection_revision, 'connection': body.connection})
                if result.get('claimed') is not True:
                    raise ProxySelectionConflict('代理切换授权已失效，请重新读取')
                return body.operation_id
            return save_task_proxy_selection(aid, body.model_dump(exclude={'operation_id'}), get_db, _db_lock, account_runtime,
                _oauth_owner_lock, _profile_lock, login_manager.has_active_name, cc2api_client._request,
                os.environ.get('V3_INTERNAL_TOKEN', ''), credential_ownership.guard if credential_ownership else None, authorize)
    except LookupError:
        raise HTTPException(404, '任务账号已不可用') from None
    except ProxySelectionConflict as error:
        raise HTTPException(409, {'code': error.code}) from None
    except (ValueError, KeyError, TypeError, OSError, RuntimeError, ConnectionError, DockerException):
        raise HTTPException(409, '代理切换未完成，请核对账号空闲状态并重新读取配置') from None


@app.get('/api/accounts/{aid}/node')
def account_node_assignment(aid: int) -> dict:
    """读取账号的权威执行节点。:param aid: 账号ID。:return: 公开归属及版本。"""
    if not cluster_service:
        raise HTTPException(503, '节点管理服务尚未就绪')
    try:
        return cluster_service.store.assignment(aid)
    except ValueError as error:
        raise HTTPException(404, str(error)) from None


@app.get('/api/agy-accounts/nodes')
def agy_node_assignments() -> dict:
    """读取已登记 AGY 的归属。@return 已登记账号和固定节点。"""
    if agy_placement is None:
        raise HTTPException(503, 'AGY 节点服务尚未就绪')
    return {'items': agy_placement.store.agy_assignments()}


@app.get('/api/agy-accounts/{account_id}/node')
def agy_node_assignment(account_id: int) -> dict:
    """读取一个 AGY 网关账号的持久节点。@param account_id 网关账号。@return 原分配及版本。"""
    if agy_placement is None:
        raise HTTPException(503, 'AGY 节点服务尚未就绪')
    try:
        result = agy_placement.store.agy_assignment(account_id)
    except ValueError as error:
        raise HTTPException(404, str(error)) from None
    row = lookup_agy_environment(account_runtime, account_id)
    return {**result, 'migration_ready': result['phase'] == 'ready' and row['generation'] > 0
        and row['state'] in ('ready', 'stopped')}


@contextmanager
def _node_migration_guard(aid: int):
    """在owner/profile顺序中冻结账号并核对中央作业，环境锁由排空后的协调器取得。

    :param aid: 原中央账号。
    :return: 当前账号与权威环境的互斥上下文。
    """
    if not account_runtime:
        raise ValueError('账号运行时尚未就绪')
    connection = get_db()
    try:
        original = _get_available_account(connection, aid, include_disabled=True)
    finally:
        connection.close()
    if original is None:
        raise ValueError('账号不存在')
    original = dict(original)
    with ExitStack() as locks:
        for guard in (_oauth_owner_lock(original['name']), _profile_lock(original['name'])):
            if not guard.acquire(blocking=False):
                raise RuntimeBusy('账号身份或配置正在操作，请先等待原操作完成')
            locks.callback(guard.release)
        connection = get_db()
        try:
            current = _get_available_account(connection, aid, include_disabled=True)
            row = connection.execute('SELECT * FROM account_environments WHERE account_id=?', (aid,)).fetchone()
        finally:
            connection.close()
        if (current is None or current['name'] != original['name'] or current['profile_path'] != original['profile_path']
                or row is None):
            raise ValueError('账号或环境已变化，请重新读取归属')
        account, environment = dict(current), dict(row)
        if 'account_deletion' in json.loads(environment['fingerprint_json']):
            raise RuntimeBusy('原工程账号正在删除')
        _require_oauth_owner_transition_idle(account)
        if credential_ownership:
            credential_ownership.guard(account)
        if account_runtime.environment_jobs(environment['environment_id']):
            raise RuntimeBusy('账号仍有实际CLI作业，请先收口')
        yield account, environment


@app.put('/api/accounts/{aid}/node')
def set_initial_account_node(aid: int, body: AccountNodeChange) -> dict:
    """人工选择首次执行节点。:param aid: 账号。:param body: 目标及原版本。:return: 持久归属。"""
    if not cluster_service or not account_runtime:
        raise HTTPException(503, '节点管理服务尚未就绪')
    connection = get_db()
    try:
        account = _get_available_account(connection, aid, include_disabled=True)
    finally:
        connection.close()
    if account is None:
        raise HTTPException(404, '账号不存在')
    account = dict(account)
    try:
        with UPDATE_GATE.admission('account-node-placement'), _oauth_owner_lock(account['name']), _profile_lock(account['name']):
            return cluster_service.assign_initial(account, account_runtime, body.node_id, body.revision)
    except (ValueError, RuntimeError) as error:
        raise HTTPException(409, str(error)) from None


account_work_coordinator: Optional[AccountWorkCoordinator] = None
gateway_work_coordinator: Optional[AccountWorkCoordinator] = None
_account_work_coordinator_lock = threading.Lock()


def _account_work_activity(aid: int) -> int:
    """读取真实任务占用。:param aid: 账号。:return: 尚未收口的占用数量。"""
    connection = get_db()
    try:
        count = connection.execute("SELECT COUNT(*) FROM runs WHERE account_id=? AND status IN ('queued','running','stopping','quota_wait')", (aid,)).fetchone()[0]
    finally:
        connection.close()
    for service in (projects_service, warmup_pi_service):
        if service is not None:
            with service.lock:
                count += int(aid in service.controllers)
    if continue_manager:
        count += int(continue_manager.has_active_account(aid))
    if account_runtime:
        with account_runtime.lock:
            count += sum(job['row']['account_id'] == aid for job in account_runtime.jobs.values())
    if cluster_terminal_sessions:
        count += len(cluster_terminal_sessions.ledger.active(aid))
    if cluster_runner and cluster_runner.project_io and cluster_runner.project_io.programs:
        count += len(cluster_runner.project_io.programs.active(aid))
    return count


def _stop_account_work(aid: int) -> None:
    """沿原执行身份停止任务并保留独立计划。:param aid: 账号。:return: None。"""
    failures = []

    def stop(action):
        try:
            action()
        except Exception as error:
            failures.append(error)

    for service in (projects_service, warmup_pi_service):
        if service is not None:
            stop(lambda service=service: service.pause(aid, disable_schedule=False))
    connection = get_db()
    try:
        runs = [row['id'] for row in connection.execute("SELECT id FROM runs WHERE account_id=? AND status IN ('queued','running','stopping','quota_wait')", (aid,))]
        batches = [row['id'] for row in connection.execute("SELECT id FROM project_iteration_batches WHERE account_id=? AND status IN ('active','pausing','stopping')", (aid,))] if project_iterations else []
    finally:
        connection.close()
    for bid in batches:
        stop(lambda bid=bid: project_iterations.transition(bid, 'stop'))
    for rid in runs:
        stop(lambda rid=rid: _stop_project_run(rid, recover_stopping=True))
    if continue_manager:
        with continue_manager._lock:
            sessions = [sid for sid, session in continue_manager.sessions.items() if session.account_id == aid]
        for sid in sessions:
            stop(lambda sid=sid: continue_manager.cleanup(sid))
    if cluster_terminal_sessions:
        for execution in cluster_terminal_sessions.ledger.active(aid):
            stop(lambda execution=execution: cluster_terminal_sessions.stop(execution['operation_id']))
    if cluster_runner and cluster_runner.project_io and cluster_runner.project_io.programs:
        programs = cluster_runner.project_io.programs
        for program in programs.active(aid):
            stop(lambda program=program: programs.cancel(program))
    if failures:
        raise RuntimeBusy('部分工作停止结果需要核对，请继续整体停用以接续原操作') from failures[0]


def _settle_account_environment(account: dict, enabled: bool, stop_id: str | None) -> None:
    """只对原绑定的已有环境收尾或准备，保留独立的资格和接单偏好。

    :param account: 仍由原启停操作持有的账号。
    :param enabled: 本次实际目标。
    :param stop_id: 尚待收口的停用编号，没有旧操作时使用当前启停编号。
    :return: 已完成，首次登记继续由原入口负责。
    """
    from agy_environment import lookup as lookup_agy
    from cluster_ssh import NodeSshError

    gateway_id = account.get('cc2api_account_id')
    if not account_runtime or gateway_id is None:
        return
    agy = account['id'] is None
    if agy:
        row = lookup_agy(account_runtime, gateway_id)
    else:
        connection = get_db()
        try:
            stored = connection.execute('SELECT e.* FROM account_environments e JOIN accounts a ON e.account_id=a.id '
                'WHERE a.id=? AND a.cc2api_account_id=? AND a.deleted_at IS NULL', (account['id'], gateway_id)).fetchone()
            row = dict(stored) if stored else None
        finally:
            connection.close()
    if not row or row['state'] == 'retired':
        return
    remote = False
    if cluster_service:
        assignment = (cluster_service.store.agy_assignment(gateway_id) if agy
            else cluster_service.store.assignment(account['id']))
        if assignment['phase'] != 'ready':
            raise RuntimeBusy('账号正在迁移，等待原节点归属稳定')
        if assignment['kind'] == 'ssh':
            remote = True
            node = cluster_service.store.get(assignment['node_id'])
            prepared = json.loads(node['preparation_json'] or '{}')
            if prepared.get('state') != 'prepared' or prepared.get('release') != account_runtime.release_id:
                raise RuntimeBusy('所属节点正在升级，完成后接续账号启停')
    if not agy and _transport_install_blocked(account):
        raise RuntimeBusy('账号正在升级，完成后接续启停')
    try:
        repair_partial = False
        if enabled and not agy and row['state'] in ('ready', 'cli_reconcile') and row['isolation_version'] == 2:
            # 角色只有部分存活时直接唤醒会进入对账。确认同代角色后走原空闲停机流程，再按新镜像准备。
            roles = (cluster_service.remote_summary(row, account_runtime, _resolve_account_cli_version(account)[0])['role_status']
                if remote else account_runtime.role_status(row))
            states = {roles.get(role) for role in ('cli', 'network', 'sender')}
            repair_partial = ('running' in states and len(states) > 1
                and states <= {'running', 'exited', 'dead', 'created'})
        if not agy and stop_id and row['generation'] > 0:
            # 丢失停止回执后，重新启用也要先核对同一操作留下的许可，严禁清理其它维护。
            with ExitStack() as locks:
                if remote:
                    node_id = assignment['node_id']
                    locks.enter_context(cluster_service.migration_nodes({'source_node_id': node_id, 'target_node_id': node_id}))
                locks.enter_context(_oauth_owner_lock(account['name']))
                locks.enter_context(_profile_lock(account['name']))
                if cluster_service and cluster_service.store.assignment(account['id']) != assignment:
                    raise RuntimeBusy('账号节点正在切换')
                if remote:
                    RemoteEnvironmentControl(cluster_service, account_runtime, cc2api_client, _quota_identity).call(
                        row, 'environment-maintenance', {'operation': 'stop', 'expected_generation': row['generation']},
                        work_stop=stop_id, recover_only=enabled and not repair_partial)
                else:
                    account_runtime.maintenance(row['environment_id'], 'stop', row['generation'],
                        work_stop=stop_id, recover_only=enabled and not repair_partial)
            if not enabled:
                return
        if enabled:
            config = cc2api_client._request('GET', f'/admin/runtime/accounts/{gateway_id}/config')
            if config.get('account_id') != gateway_id or config.get('platform') != ('antigravity' if agy else 'claude_code'):
                raise ValueError('账号运行配置归属已变化')
            # 资格和接单偏好独立保存。待授权的账号保留工作选择，授权恢复前由网关阻止调度。
            ownership = config.get('credential_ownership')
            if (config.get('status') != 'active'
                    or agy and config.get('credential_state', {}).get('phase') != 'ready'
                    or not agy and ownership is not None and (
                        ownership.get('owner') != 'gateway' or ownership.get('phase') != 'ready')):
                return
            binding = v3_transport(gateway_id, wake=True, prepare_tui=not agy and config.get('request_backend') == 'tui_v2')
            if not binding or binding.get('account_id') != gateway_id or binding.get('environment_id') != row['environment_id']:
                raise ValueError('账号环境准备回执与原绑定不一致')
        elif agy and row['state'] != 'stopped':
            # API 响应结束后仍可能有工具轮或原生工作。沿原节点门禁等待，继续复用环境页的停止校验。
            active = cc2api_client._request('GET', f'/admin/runtime/accounts/{gateway_id}/lease')
            if any(active.get(key) for key in ('active', 'waiting', 'importing', 'tui_pending', 'holders', 'lease')):
                raise RuntimeBusy('等待反重力原请求或工具轮收尾')
            v3_environment_maintenance(row['environment_id'], {'operation': 'stop', 'expected_generation': row['generation']})
    except NodeSshError as error:
        if error.reason in ('timeout', 'connection_failed'):
            raise RuntimeBusy('正在等待原账号环境可用') from error
        raise
    except HTTPException as error:
        cause = error.__context__
        if (isinstance(cause, (RuntimeBusy, OSError, RequestException))
                or isinstance(cause, NodeSshError) and cause.reason in ('timeout', 'connection_failed')):
            raise RuntimeBusy('正在等待原账号环境可用') from error
        raise ValueError('账号环境或凭据需要核对') from error


def _account_work_controller(*, gateway_only: bool = False) -> AccountWorkCoordinator:
    """取得当前进程的账号启停协调器。@param gateway_only 使用独立网关账号编号。@return 共享协调器。"""
    global account_work_coordinator, gateway_work_coordinator
    with _account_work_coordinator_lock:
        controller = gateway_work_coordinator if gateway_only else account_work_coordinator
        if controller is None:
            controller = AccountWorkCoordinator(lambda: get_db(), _db_lock, _oauth_owner_lock, cc2api_client,
                _stop_account_work, _account_work_activity, environment=_settle_account_environment, gateway_only=gateway_only)
            if gateway_only:
                gateway_work_coordinator = controller
            else:
                account_work_coordinator = controller
        return controller


class AccountWorkIn(BaseModel):
    """整体启停目标。:param enabled: 是否允许账号工作。"""
    enabled: StrictBool
    model_config = ConfigDict(extra='forbid')


@app.get('/api/accounts/{aid}/work-control')
def account_work_status(aid: int) -> dict:
    """读取整体启停进度。:param aid: 账号。:return: 实际观察。"""
    try:
        return _account_work_controller().snapshot(aid)
    except ValueError as error:
        raise HTTPException(404, str(error)) from None


@app.put('/api/accounts/{aid}/work-control')
def change_account_work(aid: int, body: AccountWorkIn) -> dict:
    """协调账号整体启停。:param aid: 账号。:param body: 目标。:return: 收尾进度。"""
    try:
        # 已受理的管理请求沿用原准入，避免在平台刚切入维护时重复申请。
        with nullcontext() if UPDATE_GATE.continuing() else UPDATE_GATE.admission('account-work-control'):
            return _account_work_controller().change(aid, body.enabled)
    except (ValueError, RuntimeBusy) as error:
        raise HTTPException(409, str(error)) from None
    except (ConnectionError, OSError):
        raise HTTPException(503, '整体启停结果待核对，请按原账号重试') from None


@app.get('/api/gateway-accounts/{gateway_id}/work-control')
@app.put('/api/gateway-accounts/{gateway_id}/work-control')
def gateway_account_work(gateway_id: int, request: Request, body: Optional[AccountWorkIn] = None) -> dict:
    """按原关联定位整体控制入口。:param gateway_id: 网关账号。:param request: 原方法。:param body: 目标。:return: 实际进度。"""
    if request.method == 'PUT' and body is None:
        raise HTTPException(422, '请提交整体启停目标')
    connection = get_db()
    try:
        row = connection.execute('SELECT id FROM accounts WHERE cc2api_account_id=? AND deleted_at IS NULL', (gateway_id,)).fetchone()
    finally:
        connection.close()
    controller = _account_work_controller(gateway_only=row is None)
    account_id = row['id'] if row else gateway_id
    try:
        if request.method == 'PUT':
            if body is None:
                raise HTTPException(422, '请提交整体启停目标')
            with nullcontext() if UPDATE_GATE.continuing() else UPDATE_GATE.admission('account-work-control'):
                return controller.change(account_id, body.enabled, expected_gateway=gateway_id)
        return controller.snapshot(account_id)
    except ValueError as error:
        raise HTTPException(409, str(error)) from None
    except OSError:
        raise HTTPException(503, '网关整体工作状态待核对') from None


@app.get("/api/accounts")
def list_accounts():
    """读取账号、OAuth 状态和已保存节点归属。

    :return: 账号资料、节点归属及缓存观察摘要。
    """
    ownerships = credential_ownership.summaries() if credential_ownership else {}
    nodes = cluster_service.store.assignment_summaries() if cluster_service else {}
    conn = get_db()
    try:
        environment_field = 'e.environment_id' if account_runtime else 'NULL'
        environment_join = 'LEFT JOIN account_environments e ON e.account_id=a.id ' if account_runtime else ''
        rows = conn.execute(
            f"SELECT a.*, s.value AS display_name,{environment_field} AS owned_environment_id FROM accounts a "
            + environment_join + "LEFT JOIN app_settings s "
            "ON s.key='account_display_name:' || a.id WHERE a.deleted_at IS NULL ORDER BY a.id"
        ).fetchall()
        accounts = []
        for row in rows:
            if _login_save_pending(conn, row["name"]):
                continue
            account = dict(row)
            account["effective_claude_code_version"], account["claude_code_version_source"] = _resolve_account_cli_version(account)
            account.update(nodes.get(account['id'], {'node': None, 'node_observation': None}))
            account['credential_ownership'] = ownerships.get(account['id'])
            account['warmup_engine'] = 'projects' if isinstance(warmup_pi_service, ProjectsService) else 'worker'
            account['project_pi'] = None
            if isinstance(warmup_pi_service, ProjectsService):
                agents = warmup_pi_service.state(account['id'], summary_only=True)['agents']
                if agents:
                    account['project_pi'] = {key: agents[0].get(key) for key in
                        ('status', 'message', 'controller_active', 'schedule', 'work')}
            account["cli_concurrency_limit"] = min(2, PER_ACCOUNT_CONCURRENCY)
            account["upstream_proxy_scheme"] = _normalize_upstream_proxy_scheme(
                account.get("upstream_proxy_scheme")
            )
            timezone = _normalize_account_timezone(account.get("timezone"))
            account["timezone"] = timezone
            account["effective_timezone"] = _effective_account_timezone(
                account,
                timezone,
            )
            account["timezone_mode"] = "manual" if timezone else "auto"
            account["run_window"] = _account_run_window(account, public=True, zone=account["effective_timezone"])
            account.update(_account_oauth_status(account))
            account["passive_quota"] = _public_quota(account)
            policies = quota_guard.policy_snapshots(account) if quota_guard else {}
            quota_policy = policies.get("normal", {})
            account["quota_policy"] = {key: quota_policy.get(key) for key in (
                "enabled", "limits", "hit", "unknown", "blocked", "resume_at", "message", "refresh_retry_at")}
            warmup_state = policies.get("warmup", {})
            account["warmup_quota"] = {key: warmup_state.get(key) for key in (
                "enabled", "limits", "hit", "unknown", "blocked", "sample_used", "resume_at", "message")}
            accounts.append(account)
        return accounts
    finally:
        conn.close()


@app.get("/api/cc2api/accounts")
def list_cc2api_accounts():
    """
    返回可关联账号，包含由本地接管且保留原停用状态的目标。

    :return: 不含任何凭据的账号摘要列表
    """
    try:
        accounts = cc2api_client.list_accounts()
    except ConnectionError as exc:
        raise HTTPException(502, _redact_cc2api_error(exc))
    except ValueError as exc:
        raise HTTPException(400, _redact_cc2api_error(exc))
    local_targets = {value['remote_id'] for value in credential_ownership.summaries().values()
        if value['owner'] == 'local' and value['phase'] == 'ready'} if credential_ownership else set()
    if credential_ownership:
        local_targets.update(credential_ownership.authorized_targets(accounts))
    return [
        _cc2api_account_summary(account)
        for account in accounts
        if _cc2api_account_is_active_oauth(account)
            or (account['id'] in local_targets and account.get('auth_type') == 'oauth')
    ]


def _v3_cli_identity(account: dict) -> dict:
    """在既有账号 owner 锁内保护 profile 与固定环境的身份导出。

    :param account: 当前 bench 账号
    :return: 已核验的无凭据 CLI 身份载荷
    """
    with _profile_lock(account["name"]):
        owner=_remote_credential_owner(account)
        if owner is not None:
            return owner.identity_import(account)
        return account_runtime.identity_import(account, _resolve_account_cli_version(account)[0])


def _v3_matched_cli_identity(account: dict) -> dict:
    """已有Gateway目标只核对Node设备，保留本机原首次环境准备。"""
    owner=_remote_credential_owner(account)
    return _v3_cli_identity_readonly(account) if owner is not None else _v3_cli_identity(account)


def _prepare_initial_remote_owner(account: dict) -> None:
    """显式关联的目标核对后准备首次Node布局，纯材料读取保持只读。

    :param account: 原owner锁内的正式账号。
    :return: None；已有实际代次沿原Node HOME读取。
    """
    owner=_remote_credential_owner(account)
    if owner is not None:
        with _profile_lock(account['name']):
            row=account_runtime._row(account['name'],account['id'])
            if row['generation']==0:
                cluster_service.prepare_remote_cli(account,account_runtime,cc2api_client,_quota_identity(account))


def _v3_cli_identity_readonly(account: dict, version: str | None = None) -> dict:
    """核对已完成本地新授权的原设备，不唤醒或改写环境。

    :param account: 原账号。
    :param version: 原登录冻结的精确版本；未提供时沿用账号当前版本。
    :return: 已核验设备身份及固定环境 ID。
    """
    with _profile_lock(account['name']):
        owner=_remote_credential_owner(account)
        if owner is not None:
            return owner.read_identity(account,version)
        row = account_runtime._row(account['name'], account['id'])
        identity = account_runtime.read_cli_identity(row, version or _resolve_account_cli_version(account)[0])
        return {**identity, 'environment_id': row['environment_id']}


@app.post("/api/accounts/{aid}/cc2api/sync")
def sync_account_to_cc2api(aid: int):
    """
    把单个 bench 账号安全创建或关联到 cc2api。

    :param aid: bench accounts.id
    :return: 绑定结果和脱敏 cc2api 账号摘要
    """
    return _associate_account_to_cc2api(aid, "sync")


class Cc2apiBindingIn(BaseModel):
    """显式关联已有账号的请求体，仅接受目标账号 ID。"""

    model_config = ConfigDict(extra="forbid")
    cc2api_account_id: StrictInt


@app.post("/api/accounts/{aid}/cc2api/create")
def create_account_in_cc2api(aid: int) -> dict:
    """仅创建并关联新 cc2api 账号，不自动改为关联已有账号。

    :param aid: bench 账号 ID。
    :return: 新建账号的脱敏结果。
    """
    return _associate_account_to_cc2api(aid, "create")


@app.post("/api/accounts/{aid}/cc2api/bind")
def bind_account_to_cc2api(aid: int, body: Cc2apiBindingIn) -> dict:
    """仅关联显式选择的已有账号，不创建账号或修改养号设置。

    :param aid: bench 账号 ID。
    :param body: 目标 cc2api 账号 ID。
    :return: 已关联账号的脱敏结果。
    """
    if body.cc2api_account_id <= 0:
        raise HTTPException(400, "请选择有效的 cc2api 账号")
    return _associate_account_to_cc2api(aid, "bind", body.cc2api_account_id)


@app.post("/api/accounts/{aid}/cc2api/process")
def update_account_process(aid: int) -> dict:
    """只更新原关联账号的进程指标，不解析或刷新凭据。

    :param aid: bench 账号 ID。
    :return: 指标更新结果，不包含秘密。
    """
    if not account_runtime:
        raise HTTPException(409, "进程实测仅支持 v3 固定账号环境")
    connection = get_db()
    try:
        account = _get_available_account(connection, aid)
        if not account:
            raise HTTPException(404, "账号不存在或已停用")
        account = dict(account)
    finally:
        connection.close()
    with _oauth_owner_lock(account["name"]):
        connection = get_db()
        try:
            account = dict(_get_available_account(connection, aid) or {})
        finally:
            connection.close()
        if not account:
            raise HTTPException(404, "账号不存在或已停用")
        if account.get("cc2api_account_id") is None:
            raise HTTPException(409, "账号尚未关联 cc2api，无法更新进程指标")
        _require_oauth_owner_transition_idle(account)
        try:
            with _profile_lock(account["name"]):
                remote = _remote_account_logins(account)
                if remote is not None:
                    cluster_service.prepare_remote_cli(account, account_runtime, cc2api_client, _quota_identity(account))
                    configuration = cc2api_client._request('GET', f"/admin/runtime/accounts/{int(account['cc2api_account_id'])}/config")
                    payload = remote.identity_reader.process(account, configuration)
                else:
                    payload = account_runtime.process_identity_import(account, _resolve_account_cli_version(account)[0])
            result = cc2api_client._request("POST",
                f"/admin/accounts/{int(account['cc2api_account_id'])}/cli-process/import", payload)
        except ConnectionError as exc:
            raise HTTPException(502, _redact_cc2api_error(exc))
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(409, _redact_cc2api_error(exc))
    return {"ok": True, "cc2api_account_id": account["cc2api_account_id"],
        "canonical_process": result["canonical_process"]}


def _cc2api_creation_payload(account: dict, profile: dict, observed: Optional[dict]) -> dict:
    """构造任务侧首次创建载荷，沿部署策略选择 Claude 运行时和额度闸线。

    :param account: 本地账号。
    :param profile: 已读取的身份与凭据。
    :param observed: v3 已核验 CLI 身份，旧模式为 None。
    :return: 只交给受信任管理端的创建载荷。
    """
    return {**({'cli_identity': observed} if observed is not None else {}),
        'name': account['name'], 'email': profile['email'], 'auth_type': 'oauth',
        'access_token': profile['access_token'], 'refresh_token': profile['refresh_token'],
        'expires_at': profile['expires_at'], 'proxy_url': _account_proxy_url(account),
        'account_uuid': profile.get('account_uuid'), 'organization_uuid': profile.get('organization_uuid'),
        'subscription_type': profile.get('subscription_type'), 'rate_limit_tier': profile.get('rate_limit_tier'),
        'allow_fast_mode': False,
        'request_backend': 'native293',
        'five_hour_usage_limit_percent': _DEFAULT_FIVE_HOUR_USAGE_LIMIT_PERCENT,
        'seven_day_usage_limit_percent': _DEFAULT_SEVEN_DAY_USAGE_LIMIT_PERCENT,
        'upstream_session_pool_enabled': True,
        'upstream_session_pool_size': 4, 'upstream_session_refresh_policy': 'owner_only',
        'concurrency': 4, 'rpm_limit': 50}


def _associate_account_to_cc2api(aid: int, action: str, target_id: Optional[int] = None) -> dict:
    """复用创建/关联的所有权保护，由入口显式限定动作。

    :param aid: bench 账号 ID。
    :param action: create、bind 或旧接口 sync。
    :param target_id: 显式关联的目标 ID。
    :return: 绑定结果与脱敏账号摘要。
    """
    conn = get_db()
    try:
        row = _get_available_account(conn, aid)
        if not row:
            raise HTTPException(404, "账号不存在或已停用")
        account = dict(row)
    finally:
        conn.close()
    with _oauth_owner_lock(str(account["name"])):
        with _cc2api_binding_lock:
            conn = get_db()
            try:
                current_row = _get_available_account(conn, aid)
                if not current_row:
                    raise HTTPException(404, "账号不存在或已停用")
                account = dict(current_row)
            finally:
                conn.close()
            if credential_ownership:
                try:
                    result = credential_ownership.associate(account, action, target_id)
                    result['cc2api_account'] = _cc2api_account_summary(result['cc2api_account'])
                    return result
                except ConnectionError:
                    raise HTTPException(503, '凭据交接结果尚未确认，请重试原操作或在环境页对账') from None
                except (ValueError, RuntimeError) as error:
                    raise HTTPException(409, _redact_cc2api_error(error)) from None
            existing_binding = account.get("cc2api_account_id")
            if existing_binding is not None and action != "sync":
                raise HTTPException(409, "账号已经关联 cc2api，无需再次创建或关联")
            if existing_binding is None:
                _require_oauth_owner_transition_idle(account)
            try:
                profile = _read_bench_profile_identity(account["name"])
            except ValueError as exc:
                raise HTTPException(400, str(exc))
            try:
                cc2api_accounts = cc2api_client.list_accounts()
                if existing_binding is not None:
                    matched = next(
                        (
                            item
                            for item in cc2api_accounts
                            if int(item.get("id") or 0) == int(existing_binding)
                        ),
                        None,
                    )
                    if not matched:
                        raise ValueError("当前绑定的 cc2api 账号不存在")
                    created = False
                else:
                    if action == "bind":
                        matched = next((item for item in cc2api_accounts if int(item.get("id") or 0) == target_id), None)
                        if matched is None:
                            raise ValueError("所选 cc2api 账号不存在，未创建或关联任何账号")
                    else:
                        matched = _find_cc2api_account_for_profile(profile, cc2api_accounts)
                        if action == "create" and matched is not None:
                            raise ValueError("已有匹配的 cc2api 账号，请使用“关联已有账号”")
                    created = matched is None
                    if matched is None:
                        observed = _v3_cli_identity(account) if account_runtime else None
                        matched = cc2api_client.create_account(_cc2api_creation_payload(account, profile, observed))
                if not _cc2api_account_is_active_oauth(matched):
                    raise ValueError("匹配到的 cc2api 账号不是 active OAuth 账号")
                _validate_cc2api_identity(profile, matched)
                if account_runtime and existing_binding is None and not created:
                    observed = _v3_cli_identity(account)
                    if matched.get("device_id") != observed["device_id"]:
                        raise ValueError("已有 cc2api 设备身份与 CLI 观测不一致，保留已有身份并阻止绑定")
                cc2api_account_id = int(matched.get("id") or 0)
                if cc2api_account_id <= 0:
                    raise ValueError("cc2api 账号 ID 无效")
                _require_cc2api_binding_available(aid, cc2api_account_id)
                metadata = {key: profile[key] for key in ("subscription_type", "rate_limit_tier") if profile.get(key) is not None}
                if not created and metadata:
                    matched = cc2api_client.update_subscription_metadata(cc2api_account_id, metadata)
                _resolve_and_sync_cc2api_credentials(
                    account["name"],
                    cc2api_account_id,
                    2400,
                )
            except ConnectionError as exc:
                raise HTTPException(502, _redact_cc2api_error(exc))
            except ValueError as exc:
                raise HTTPException(409, _redact_cc2api_error(exc))

            with _runtime_owner_transition(account, cc2api_account_id, existing_binding is None):
                with _db_lock:
                    conn = get_db()
                    try:
                        with conn:
                            current = _get_available_account(conn, aid)
                            if not current:
                                raise HTTPException(404, "账号不存在或已停用")
                            current_binding = current["cc2api_account_id"]
                            if current_binding is not None and int(current_binding) != cc2api_account_id:
                                raise HTTPException(409, "bench 账号已绑定其他 cc2api 账号")
                            if current_binding is None:
                                if action == "sync":
                                    conn.execute(
                                        "UPDATE accounts SET cc2api_account_id=?, warmup_enabled=0, "
                                        "warmup_next_run_at=NULL, warmup_last_status='off', warmup_last_error=NULL "
                                        "WHERE id=?", (cc2api_account_id, aid))
                                else:
                                    conn.execute("UPDATE accounts SET cc2api_account_id=? WHERE id=?", (cc2api_account_id, aid))
                    except sqlite3.IntegrityError:
                        raise HTTPException(409, "该 cc2api 账号已绑定其他 bench 账号")
                    finally:
                        conn.close()
    if account_runtime:
        current_account = dict(account, cc2api_account_id=cc2api_account_id)
        row = account_runtime._row(account["name"], aid)
        account_runtime.sync_credentials(row, current_account)
    return {
        "ok": True,
        "created": created,
        "cc2api_account": _cc2api_account_summary(matched),
    }


@app.put("/api/accounts/{aid}/warmup")
def update_account_warmup(aid: int, body: WarmupConfigIn):
    """
    工程模式只保存账号额度；旧环境保留绑定和小时计划兼容。

    :param aid: bench accounts.id
    :param body: 可选 cc2api 账号 ID、开关、小时区间和阈值
    :return: 保存后的调度状态
    """
    low = int(body.interval_min_hours)
    high = int(body.interval_max_hours)
    if low < 1 or high < 1 or low > 720 or high > 720:
        raise HTTPException(400, "养号间隔必须为 1-720 小时")
    if high < low:
        raise HTTPException(400, "最大养号间隔不能小于最小间隔")
    threshold_fields = ("warmup_quota_5h_limit_percent", "warmup_quota_7d_limit_percent")
    for field in threshold_fields:
        value = getattr(body, field)
        if value is not None and not 1 <= value <= 100:
            raise HTTPException(400, "任务与养号额度阈值必须为 1-100 的已用百分比整数")
    conn = get_db()
    try:
        row = _get_available_account(conn, aid)
        if not row:
            raise HTTPException(404, "账号不存在或已停用")
        account = dict(row)
    finally:
        conn.close()
    if isinstance(warmup_pi_service, ProjectsService):
        if any(field in body.model_fields_set for field in ('enabled', 'interval_min_hours', 'interval_max_hours')):
            raise HTTPException(409, '工程养号使用独立的养号迭代计划，请在养号迭代页面设置定时；此接口只保存额度阈值')
        if body.cc2api_account_id is not None and body.cc2api_account_id != account.get('cc2api_account_id'):
            raise HTTPException(409, '请使用账号关联入口修改绑定，额度保存不会改写凭据')
        with _db_lock:
            conn = get_db()
            try:
                with conn:
                    current = _get_available_account(conn, aid)
                    if not current:
                        raise HTTPException(404, '账号不存在或已停用')
                    for field in threshold_fields:
                        if field in body.model_fields_set:
                            conn.execute(f'UPDATE accounts SET {field}=? WHERE id=?', (getattr(body, field), aid))
            finally:
                conn.close()
        if quota_guard:
            quota_guard._publish(_projects_account(aid))
        if any(field in body.model_fields_set for field in threshold_fields):
            for service in (projects_service, warmup_pi_service):
                if isinstance(service, ProjectsService):
                    service.recheck_waiting(aid)
        return {'ok': True, 'engine': 'projects'}
    with _oauth_owner_lock(str(account["name"])):
        with _cc2api_binding_lock:
            conn = get_db()
            try:
                current_row = _get_available_account(conn, aid)
                if not current_row:
                    raise HTTPException(404, "账号不存在或已停用")
                account = dict(current_row)
            finally:
                conn.close()
            current_binding = account.get("cc2api_account_id")
            target_binding = int(body.cc2api_account_id) if body.cc2api_account_id is not None else current_binding
            binding_changes = body.cc2api_account_id is not None and current_binding != target_binding
            if credential_ownership and binding_changes:
                if current_binding is not None:
                    raise HTTPException(409, '切换凭据所有者请先显式解绑，再关联已有账号')
                try:
                    credential_ownership.associate(account, 'bind', target_binding)
                    account = credential_ownership._account(aid)
                    current_binding = account.get('cc2api_account_id')
                    binding_changes = False
                except ConnectionError:
                    raise HTTPException(503, '凭据交接结果尚未确认，请重试或对账') from None
                except (ValueError, RuntimeError) as error:
                    raise HTTPException(409, _redact_cc2api_error(error)) from None
            if binding_changes:
                _require_oauth_owner_transition_idle(account)

            enabled = bool(body.enabled)
            if enabled and target_binding is None and not account_runtime:
                raise HTTPException(409, "启用定时养号前请先同步并绑定 cc2api OAuth 账号")
            if enabled and target_binding is None:
                try:
                    _read_bench_profile_identity(account["name"])
                except ValueError:
                    raise HTTPException(409, "本地 OAuth 凭据不完整，请先完成该账号 CLI 登录") from None
            if binding_changes or (enabled and target_binding is not None):
                try:
                    profile = _read_bench_profile_identity(account["name"])
                    cc2api_accounts = cc2api_client.list_accounts()
                    selected = next(
                        (
                            item
                            for item in cc2api_accounts
                            if int(item.get("id") or 0) == int(target_binding)
                        ),
                        None,
                    )
                    if not selected or not _cc2api_account_is_active_oauth(selected):
                        raise ValueError("选择的 cc2api 账号不可用")
                    _validate_cc2api_identity(profile, selected)
                    if account_runtime and binding_changes:
                        observed = _v3_cli_identity(account)
                        if selected.get("device_id") != observed["device_id"]:
                            raise ValueError("已有 cc2api 设备身份与 CLI 观测不一致，保留已有身份并阻止绑定")
                    _require_cc2api_binding_available(aid, int(target_binding))
                    # 仅调整计划时不在 Pi 思考或原生执行期间重写该账号凭据。
                    if binding_changes or not (pi_owners and pi_owners.owner(aid)):
                        _resolve_and_sync_cc2api_credentials(
                            account["name"],
                            int(target_binding),
                            2400,
                        )
                except ConnectionError as exc:
                    raise HTTPException(502, _redact_cc2api_error(exc))
                except ValueError as exc:
                    raise HTTPException(409, _redact_cc2api_error(exc))

            next_run_at = time.time() + random.uniform(low * 3600, high * 3600) if enabled else None
            with _runtime_owner_transition(account, target_binding, binding_changes):
                with _db_lock:
                    conn = get_db()
                    try:
                        with conn:
                            current = _get_available_account(conn, aid)
                            if not current:
                                raise HTTPException(404, "账号不存在或已停用")
                            active = conn.execute(
                                "SELECT id, status FROM runs WHERE account_id=? AND run_kind='warmup' "
                                "AND status IN ('queued','running','stopping','quota_wait') LIMIT 1",
                                (aid,),
                            ).fetchone()
                            # 此分支仅保留非 v3 的旧 worker 兼容，工程养号在上方已明确分流。
                            saved_next = (None if active else next_run_at) if enabled else None
                            saved_status = active['status'] if active and enabled else 'scheduled' if enabled else 'off'
                            conn.execute(
                                "UPDATE accounts SET warmup_enabled=?, "
                                "warmup_interval_min_hours=?, warmup_interval_max_hours=?, "
                                "warmup_next_run_at=?, warmup_last_status=?, warmup_last_error=?, "
                                "warmup_auth_failures=0 WHERE id=?",
                                (
                                    int(enabled),
                                    low,
                                    high,
                                    saved_next,
                                    saved_status,
                                    None,
                                    aid,
                                ),
                            )
                            if binding_changes:
                                conn.execute("UPDATE accounts SET cc2api_account_id=? WHERE id=?", (target_binding, aid))
                            # 旧客户端省略新字段时保留策略，null 才明确关闭某个窗口。
                            for field in threshold_fields:
                                if field in body.model_fields_set:
                                    conn.execute(f"UPDATE accounts SET {field}=? WHERE id=?", (getattr(body, field), aid))
                            if not enabled and active and active["status"] == "quota_wait":
                                conn.execute("UPDATE runs SET status='stopped',stop_requested_at=?,ended_at=? WHERE id=? AND status='quota_wait'",
                                             (time.time(), time.time(), active["id"]))
                    except sqlite3.IntegrityError:
                        raise HTTPException(409, "该 cc2api 账号已绑定其他 bench 账号")
                    finally:
                        conn.close()
            if quota_guard:
                connection = get_db()
                try:
                    current = connection.execute("SELECT * FROM accounts WHERE id=?", (aid,)).fetchone()
                finally:
                    connection.close()
                quota_guard._publish(dict(current))
    return {"ok": True, "enabled": enabled, "next_run_at": saved_next}


@app.post("/api/accounts/{aid}/warmup/run")
def run_account_warmup_now(aid: int):
    """
    显式启动独立养号工程，不隐式开启任何定时计划。

    :param aid: bench accounts.id
    :return: 是否启动、真实工作 ID 和当前工程状态。
    """
    if not warmup_scheduler:
        raise HTTPException(500, "养号调度器尚未就绪")
    connection = get_db()
    try:
        account = _get_available_account(connection, aid)
    finally:
        connection.close()
    if account:
        policy = _account_run_window(dict(account))
        if not policy["allowed"]:
            raise HTTPException(409, _window_message(policy))
    try:
        result = warmup_scheduler.trigger_account(aid)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    if result.get("started") or result.get('engine') == 'projects':
        return result
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT warmup_last_status, warmup_last_error, warmup_last_run_id "
            "FROM accounts WHERE id=? AND deleted_at IS NULL",
            (aid,),
        ).fetchone()
        if not row:
            raise HTTPException(404, "账号不存在")
        return {**result, **dict(row)}
    finally:
        conn.close()


@app.post("/api/accounts/{aid}/warmup/resume")
def resume_account_warmup(aid: int, body: WarmupProjectsResumeIn | None = None):
    """
    恢复原未完成工程，保留工作与会话，不自行解除硬门禁。

    :param aid: bench accounts.id
    :param body: 可选计划开关，省略时不改变原计划。
    :return: 原工作和当前计划；旧环境返回兼容计划状态。
    """
    if isinstance(warmup_pi_service, ProjectsService):
        if not _projects_account(aid):
            raise HTTPException(404, '账号不存在或已停用')
        try:
            with warmup_pi_service.lock:
                agents = warmup_pi_service.state(aid)['agents']
                agent = agents[0] if agents else None
                work = agent.get('work') if agent else None
                if not agent or not agent['controller_active'] and (not work or work['status'] in ('passed', 'stopped')):
                    raise ValueError('没有可恢复的未完成工程，请在养号迭代中启动新目标')
                enabled = body.enable_schedule if body else None
                if enabled is not None and enabled != agent['schedule']['enabled']:
                    warmup_pi_service.configure_schedule(aid, enabled, agent['schedule']['interval_minutes'],
                        agent['schedule']['interval_max_minutes'])
                view = warmup_pi_service.start(aid)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        current = view['agents'][0]
        return {'ok': True, 'engine': 'projects', 'work_id': (current.get('work') or {}).get('id'),
            'next_run_at': current['schedule']['next_run_at'], 'state': view}
    if V3_ENABLED:
        raise HTTPException(503, '工程养号服务尚未就绪，不会回退到题库执行')
    with _db_lock:
        conn = get_db()
        try:
            with conn:
                row = conn.execute(
                    "SELECT * FROM accounts WHERE id=? AND enabled=1 AND deleted_at IS NULL",
                    (aid,),
                ).fetchone()
                if not row:
                    raise HTTPException(404, "已绑定账号不存在或已停用")
                account = dict(row)
                active = conn.execute(
                    "SELECT id, status FROM runs WHERE account_id=? AND run_kind='warmup' "
                    "AND status IN ('queued','running','stopping','quota_wait') LIMIT 1",
                    (aid,),
                ).fetchone()
                next_run_at = None if active else warmup_scheduler._next_run_at(account) if warmup_scheduler else None
                conn.execute(
                    "UPDATE accounts SET warmup_enabled=1, warmup_next_run_at=?, "
                    "warmup_last_status=?, warmup_last_error=NULL, warmup_auth_failures=0 WHERE id=?",
                    (next_run_at, active["status"] if active else "scheduled", aid),
                )
        finally:
            conn.close()
    return {"ok": True, "next_run_at": next_run_at}


@app.delete("/api/accounts/{aid}/cc2api-binding")
def delete_account_cc2api_binding(aid: int):
    """
    解除 bench 与 cc2api 绑定并停止未来养号调度。

    :param aid: bench accounts.id
    :return: 解绑成功标记
    """
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT * FROM accounts WHERE id=? AND deleted_at IS NULL",
            (aid,),
        ).fetchone()
        if not row:
            raise HTTPException(404, "账号不存在")
        account = dict(row)
    finally:
        conn.close()
    with _oauth_owner_lock(str(account["name"])):
        conn = get_db()
        try:
            current = conn.execute(
                "SELECT * FROM accounts WHERE id=? AND deleted_at IS NULL",
                (aid,),
            ).fetchone()
            if not current:
                raise HTTPException(404, "账号不存在")
            account = dict(current)
        finally:
            conn.close()
        _require_oauth_owner_transition_idle(account)
        if credential_ownership:
            try:
                return credential_ownership.detach(account)
            except ConnectionError:
                raise HTTPException(503, '解绑交接结果尚未确认，请重试解绑或在环境页对账') from None
            except (ValueError, RuntimeError) as error:
                raise HTTPException(409, _redact_cc2api_error(error)) from None
        with _runtime_owner_transition(account, None):
            with _db_lock:
                conn = get_db()
                try:
                    with conn:
                        cur = conn.execute(
                            "UPDATE accounts SET cc2api_account_id=NULL, warmup_enabled=0, "
                            "warmup_next_run_at=NULL, warmup_last_status='off', warmup_last_error=NULL, "
                            "warmup_auth_failures=0 WHERE id=? AND deleted_at IS NULL",
                            (aid,),
                        )
                        if cur.rowcount == 0:
                            raise HTTPException(404, "账号不存在")
                finally:
                    conn.close()
    return {"ok": True}


@app.delete("/api/accounts/{aid}")
def delete_account(aid: int, environment_id: str | None = None):
    """
    删除账号；已有历史引用时软删除并退出可用集合。

    :param aid: bench accounts.id
    :param environment_id: 列表中看到的环境标识，用于区分同名重建后的账号。
    :return: 删除方式和历史引用计数
    """
    return _delete_account(aid, expected_environment=environment_id)


def _delete_account(aid: int, expected=None, expected_environment=None):
    """在原所有者锁内删除，巡检只能接续持久化的原环境。"""
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT * FROM accounts WHERE id=? AND deleted_at IS NULL",
            (aid,),
        ).fetchone()
        if account_runtime and expected_environment is not None:
            if not re.fullmatch('[a-f0-9]{32}', expected_environment):
                raise HTTPException(400, '原环境标识无效')
            archived = conn.execute("SELECT 1 FROM account_environments WHERE state='retired' AND environment_id=? "
                "AND json_extract(fingerprint_json,'$.account_deletion.account_id')=?", (expected_environment,aid)).fetchone()
            if archived:
                return {"ok": True, "deleted": True}
        if not row:
            if account_runtime and expected_environment is None and conn.execute(
                    "SELECT 1 FROM account_environments WHERE state='retired' "
                    "AND json_extract(fingerprint_json,'$.account_deletion.account_id')=?",(aid,)).fetchone():
                return {"ok": True, "deleted": True}
            raise HTTPException(404, "账号不存在")
        account = dict(row)
    finally:
        conn.close()
    with _oauth_owner_lock(str(account["name"])):
        conn = get_db()
        try:
            current = conn.execute(
                "SELECT * FROM accounts WHERE id=? AND deleted_at IS NULL",
                (aid,),
            ).fetchone()
            if not current:
                raise HTTPException(404, "账号不存在")
            account = dict(current)
        finally:
            conn.close()
        _require_oauth_owner_transition_idle(account)
        scope = None
        if account_runtime:
            original_id = expected['environment_id'] if expected is not None else expected_environment
            if original_id is not None:
                # 旧后台任务或迟到的页面请求只能使用原运行环境。
                connection = get_db()
                try:
                    current = connection.execute("SELECT * FROM account_environments WHERE account_id=? AND environment_id=?",
                        (aid, original_id)).fetchone()
                    if current is None:
                        raise HTTPException(409, '原删除操作的环境已经变化')
                    row = dict(current)
                finally:
                    connection.close()
            else:
                row = account_runtime._row(account['name'], aid)
            assignment = cluster_service.store.assignment(aid) if cluster_service else {'node_key':'local', 'revision':1}
            with account_runtime.environment_lock(row['environment_id']), _db_lock:
                connection = get_db()
                try:
                    with connection:
                        scope = remember_deletion(connection, account, row, assignment, expected)
                except ValueError as error:
                    raise HTTPException(409, str(error)) from None
                finally:
                    connection.close()
        if credential_ownership:
            try:
                credential_ownership.retire(account)
                account = credential_ownership._account(aid)
            except ConnectionError:
                raise HTTPException(503, '删除前的凭据暂停结果尚未确认，请重试原操作或对账') from None
            except ValueError as error:
                raise HTTPException(409, _redact_cc2api_error(error)) from None
        with _runtime_owner_transition(account, None, handoff_credentials=False):
            with _db_lock:
                conn = get_db()
                try:
                    with conn:
                        current = conn.execute(
                            "SELECT * FROM accounts WHERE id=? AND deleted_at IS NULL",
                            (aid,),
                        ).fetchone()
                        if not current:
                            raise HTTPException(404, "账号不存在")
                        if scope is not None:
                            if cluster_service:
                                assignment = conn.execute("SELECT n.node_key,b.revision,b.phase FROM account_node_assignments b "
                                    "JOIN cluster_nodes n ON n.id=b.node_id WHERE b.account_id=?", (aid,)).fetchone()
                                if not assignment or tuple(assignment) != (scope['node_key'],scope['revision'],'ready'):
                                    raise ValueError('原删除作业的节点归属已变化')
                            archive_environment(conn, scope)
                        counts = _account_reference_counts(conn, aid)
                        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='node_login_drafts'").fetchone():
                            drafts = conn.execute("SELECT count(*) FROM node_login_drafts WHERE saved_account_id=?", (aid,)).fetchone()[0]
                            if drafts:
                                counts['saved_login_drafts'] = drafts
                        if sum(counts.values()) > 0:
                            # 任务、批次和 run 都按 account_id 保存历史引用；软删除能保留
                            # 历史语义，同时让后台刷新器和新运行入口都不再选中该账号。
                            conn.execute(
                                "UPDATE accounts SET enabled=0, deleted_at=?, cc2api_account_id=NULL, "
                                "warmup_enabled=0, warmup_next_run_at=NULL, warmup_last_status='off' "
                                "WHERE id=?",
                                (time.time(), aid),
                            )
                            return {
                                "ok": True,
                                "deleted": True,
                                "soft_deleted": True,
                                "references": counts,
                            }
                        conn.execute("DELETE FROM warmup_quota_admissions WHERE account_id=?", (aid,))
                        conn.execute("DELETE FROM accounts WHERE id=?", (aid,))
                finally:
                    conn.close()
    return {"ok": True, "deleted": True, "soft_deleted": False}


@app.post("/api/accounts/{aid}/quota")
def query_account_quota(aid: int):
    """
    按账号代理或 cc2api 绑定链路查询 Claude Code 额度。

    :param aid: bench accounts.id
    :return: 前端可展示的标准化额度结果
    """
    if not runner:
        raise HTTPException(500, "runner not ready")
    conn = get_db()
    try:
        row = _get_available_account(conn, aid)
        if not row:
            raise HTTPException(404, "账号不存在或已停用")
        account = dict(row)
    finally:
        conn.close()
    with _oauth_owner_lock(str(account["name"])):
        conn = get_db()
        try:
            current_row = _get_available_account(conn, aid)
            if not current_row:
                raise HTTPException(404, "账号不存在或已停用")
            current = dict(current_row)
        finally:
            conn.close()
        current_binding = current.get("cc2api_account_id")
        if account_runtime:
            try:
                result = runner.query_quota(current)
                if quota_guard:
                    account_error = _quota_account_error(result)
                    if account_error:
                        quota_guard.record_auth_failure(current, account_error)
                    else:
                        quota_guard.record_manual_usage(current, result)
                return result
            except (ValueError, ConnectionError) as exc:
                raise HTTPException(409, _redact_cc2api_error(exc))
        if current_binding is not None:
            try:
                _sync_bound_account_credentials_locked(current, OAUTH_REFRESH_BUFFER_SEC)
                raw = cc2api_client.refresh_usage(int(current_binding))
                _sync_bound_account_credentials_locked(current, OAUTH_REFRESH_BUFFER_SEC)
                result = _format_quota_result(raw)
                if quota_guard:
                    quota_guard.record_manual_usage(current, result)
                return result
            except ConnectionError as exc:
                raise HTTPException(502, _redact_cc2api_error(exc))
            except ValueError as exc:
                raise HTTPException(400, _redact_cc2api_error(exc))
        try:
            result = runner.query_quota(current)
            if quota_guard:
                quota_guard.record_manual_usage(current, result)
            return result
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        except Exception as exc:
            raise HTTPException(500, f"额度查询失败：{exc}")


# ---------- accounts: 内嵌 OAuth 登录（WebUI 用） ----------
class LoginStartIn(BaseModel):
    """添加账号第一步：起 login 会话，配置代理走 OAuth。"""

    name: str
    timezone: Optional[str] = None
    upstream_proxy_scheme: Optional[str] = None
    upstream_socks5_host: Optional[str] = None
    upstream_socks5_port: Optional[int] = None
    upstream_socks5_user: Optional[str] = None
    upstream_socks5_pass: Optional[str] = None
    force_reauth: bool = False
    node_id: Optional[StrictInt] = None


class LoginDraftActionIn(BaseModel):
    """草稿操作必须携带页面看到的代次，防止旧页面操作新登录。

    :param generation: 页面最后读取的草稿代次
    """

    model_config = ConfigDict(extra="forbid")
    generation: str


class LoginCodeIn(BaseModel):
    """授权码投递输入；手动校验避免默认 422 回显秘密。

    :param request_id: 本次投递的幂等标识
    :param code: 完整授权码
    """

    model_config = ConfigDict(extra="forbid")
    request_id: StrictStr
    code: StrictStr


def _login_drafts() -> LoginDraftStore:
    if not account_runtime or not login_manager:
        raise HTTPException(409, "登录草稿管理仅在 v3 固定环境中可用")
    return LoginDraftStore(account_runtime, get_db, _db_lock)


def _draft_session(row: dict) -> Optional[LoginSession]:
    with login_manager._lock:
        return next((session for session in login_manager.sessions.values() if session.name == row["name"]), None)


def _login_response(session: LoginSession) -> dict:
    value={"session_id": session.sid, "ws_path": f"/api/accounts/login/ws/{session.sid}",
        "has_sidecar": session.sidecar_id is not None, "name": session.name,
        "reconnectable": bool(account_runtime) and session.phase == "authorizing",
        "cc2api_account_id": session.binding_id, "environment_id": session.environment_id,
        "draft_generation": session.draft_generation}
    if session.remote_operation and session.draft_generation is not None:
        row=cluster_draft_logins.ledger.get(session.remote_operation)
        node=cluster_draft_logins.service.store.get(row['node_id'])
        value.update(node_id=node['id'],node_name=node['name'])
    return value


def _unverified_login_draft(row: dict) -> dict:
    return {"draft_id": row["environment_id"], "environment_id": row["environment_id"],
        "name": row["name"], "generation": "unverified", "state": "reconcile",
        "session_id": None, "reconnectable": False, "credentials_ready": False,
        "credentials_present": False, "container_status": "unknown",
        "message": "草稿记录损坏或归属不一致，请检查环境；自动操作已禁用",
        "can_resume": False, "can_restart": False, "can_delete": False,
        "can_reconcile": False, "proxy_known": False, "proxy_summary": None}


def _remote_login_draft_summary(current: dict, operation: dict, acquired: bool) -> dict:
    """按冻结节点投影草稿，所有产物与容器状态均读取原Node。"""
    work=operation['record']['work']
    node=cluster_draft_logins.service.store.history_identity(operation['node_id'])
    value={**_unverified_login_draft(current),'generation':work['draft_generation'],
        'node_id':node['id'],'node_name':node['name'],'state':operation['phase']}
    if node['deleted_at'] is not None:
        value.update(state='ended', container_status='missing', message='原节点已移除，远程草稿资料已清理')
        return value
    if not acquired:
        value['message']='登录操作进行中，请稍候刷新'
        return value
    if operation['phase']=='deleting':
        value.update(can_delete=True,message='节点草稿完整清理尚未收口，请重试删除')
        return value
    try:
        preparation=cluster_draft_logins.preparation(operation)
    except Exception:
        value.update(state='reconcile',can_delete=operation['saved_account_id'] is None and
            (operation['record'].get('node_receipt') or {}).get('commit') is None,
            message='原草稿私有准备记录需要核对，可检查原资料或完整删除')
        return value
    try:
        settings=preparation.settings
        host=settings.upstream_socks5_host
        address='['+host+']' if ':' in host else host
        value.update(proxy_known=True,proxy_summary=(settings.upstream_proxy_scheme+'://'+address+':'+
            str(settings.upstream_socks5_port) if host else None))
        status=cluster_draft_logins.status(operation['operation_id'])
        pending=(operation['record'].get('node_receipt') or {}).get('commit') is not None
        # 半保存或已激活的账号仍沿原提交收口，NULL摘要不用于正式账号。
        if pending or operation['saved_account_id'] is not None:
            value.update(state='submitting',session_id=work['sid'],can_resume=True,
                credentials_ready=True,can_reconcile=operation['phase']=='reconcile',
                message='账号保存尚未完成，请继续登录并重试原提交')
            return value
        summary=cluster_draft_logins.summary(operation['operation_id'])
        phase=('reconcile' if operation['phase']=='reconcile' else
            'cancelled' if operation['phase']=='closed' else status['phase'])
        active=operation['phase'] in ('preparing','active') and status['phase'] in ('preparing','authorizing','ready_to_submit')
        value.update(state=phase,session_id=work['sid'] if active else None,
            reconnectable=active and status.get('reconnectable') is True,
            credentials_ready=active and status.get('credentials_ready') is True,
            credentials_present=summary['credentials_present'],container_status=summary['container_status'],
            can_resume=(active or operation['phase']=='closed' and summary['credentials_present']),
            can_restart=operation['phase'] in ('active','closed'),
            can_delete=operation['phase'] in ('active','closed'),
            can_reconcile=operation['phase']=='reconcile',message='原节点草稿已保留' if not active else '节点登录进行中')
    except Exception:
        value.update(state='reconcile',can_reconcile=True,can_delete=operation['record']['scope'] is None,
            message='原节点草稿状态待核对，请恢复检查或检查节点')
    return value


def _sync_remote_draft_marker(operation: dict) -> None:
    """以当前账本和明确前代Scope修复原标记写入中断，禁止接管其它代次。"""
    work=operation['record']['work']
    drafts=_login_drafts()
    with _profile_lock(work['name']):
        row=drafts.row(work['environment_id'])
        if row is None:
            raise ValueError('原节点草稿环境需要核对')
        marker=drafts.record(row)
        if marker.get('node_id')!=operation['node_id']:
            raise ValueError('原草稿节点标记已经变化')
        if marker['generation']!=work['draft_generation']:
            previous=operation['record']['previous']
            if (previous is None or previous['draft_generation']!=marker['generation']
                    or previous['source']!='login:'+str(marker.get('sid')) or marker['phase'] in ('submitting','deleting')):
                raise ValueError('原草稿代次标记需要核对')
            phase='submitting' if (operation['record'].get('node_receipt') or {}).get('commit') else 'authorizing'
            drafts.save(row,sid=work['sid'],generation=work['draft_generation'],version=work['version'],
                home=work['home'],phase=phase,created_at=operation['updated_at'])
        elif marker.get('sid')!=work['sid'] or marker.get('home')!=work['home'] or marker.get('version')!=work['version']:
            raise ValueError('原节点草稿冻结标记需要核对')
    previous=operation['record']['previous']
    if previous is not None:
        with login_manager._lock:
            old=login_manager.sessions.get(previous['source'].removeprefix('login:'))
            if old is not None and old.remote_operation==previous['operation_id'] and old.environment_id==work['environment_id']:
                login_manager.sessions.pop(old.sid)
                if login_manager._name_locks.get(old.name)==old.sid:
                    login_manager._name_locks.pop(old.name)


def _mark_remote_draft_node_prepare(operation: dict) -> None:
    """在实际节点准备前持久意图，跨代次保持已进入准备的事实。

    :param operation: owner锁内冻结的当前节点草稿账本。
    :return: None；标记失败时停止本次节点RPC。
    """
    _sync_remote_draft_marker(operation)
    work=operation['record']['work']
    drafts=_login_drafts()
    with _profile_lock(work['name']):
        row=drafts.row(work['environment_id'])
        marker=drafts.record(row)
        if (marker.get('node_id')!=operation['node_id'] or marker['generation']!=work['draft_generation']
                or marker.get('sid')!=work['sid'] or marker.get('node_key') not in (None,operation['record']['node_key'])):
            raise ValueError('原节点草稿准备意图归属已经变化')
        drafts.save(row,node_prepare_intent=True,node_key=operation['record']['node_key'])


def _remote_login_draft_action(row: dict, generation: str, action: str) -> Optional[dict]:
    """在原名称锁内分流节点草稿操作，节点记录始终先于本机运行时。"""
    with _oauth_owner_lock(row['name']):
        try:
            deletion=cluster_draft_logins.deletion(row['environment_id']) if cluster_draft_logins else None
            if action=='delete' and deletion is not None:
                if deletion.scope.name!=row['name'] or deletion.scope.draft_generation!=generation:
                    raise ValueError('原草稿删除归属已经变化')
                operation=cluster_draft_logins.ledger.find(row['environment_id'])
            else:
                drafts=_login_drafts()
                if drafts.unregistered(row):
                    if action!='delete':
                        raise ValueError('草稿准备登记尚未完成，请删除后重新配置')
                    with _profile_lock(row['name']):
                        marker=drafts.record(row)
                        drafts.delete_unregistered(row,generation)
                    with login_manager._lock:
                        login_manager.sessions.pop(marker['sid'],None)
                        if login_manager._name_locks.get(row['name'])==marker['sid']:
                            login_manager._name_locks.pop(row['name'])
                    return {'ok':True}
                operation=_remote_draft_record(row)
            if operation is None and deletion is None:
                return None
            work=operation['record']['work'] if operation else {'id':deletion.scope.operation_id,
                'sid':deletion.scope.source.removeprefix('login:'),'draft_generation':deletion.scope.draft_generation}
            if work['draft_generation']!=generation:
                raise ValueError('草稿已换代，请刷新账号列表')
            if operation is not None:
                _sync_remote_draft_marker(operation)
            if action=='delete':
                if operation is not None and (operation['saved_account_id'] is not None
                        or (operation['record'].get('node_receipt') or {}).get('commit') is not None):
                    raise ValueError('草稿已进入保存，请继续原提交')
                drafts=_login_drafts()
                with _profile_lock(row['name']):
                    drafts.save(row,phase='deleting')
                cluster_draft_logins.delete(row['environment_id'],generation,owner_locked=True)
                with _profile_lock(row['name']):
                    drafts._path(row['environment_id']).unlink(missing_ok=True)
                with login_manager._lock:
                    login_manager.sessions.pop(work['sid'],None)
                    if login_manager._name_locks.get(row['name'])==work['sid']:
                        login_manager._name_locks.pop(row['name'])
                return {'ok':True}
            if action=='reconcile':
                completed=cluster_draft_logins.reconcile(work['id'],owner_locked=True)
                if completed['saved_account_id'] is not None:
                    session=login_manager._remote_draft_session(completed)
                    _login_commit_locked(session.sid,LoginStartIn(name=row['name']))
                return {'ok':True}
            if action=='resume':
                status=cluster_draft_logins.status(work['id'])
                if status['phase'] in ('preparing','authorizing','ready_to_submit','submitting','committed'):
                    session=login_manager._remote_draft_session(operation)
                    session.phase=status['phase']
                    return _login_response(session)
            # 恢复和重登只从原私有配置派生，页面不能改变代理、版本或执行节点。
            try:
                updated=cluster_draft_logins.retry(work['id'],'recover' if action=='resume' else 'authorize',
                    int(time.time())+int(os.environ.get('V3_LOGIN_TTL_SECONDS','1800')),owner_locked=True)
            finally:
                latest=cluster_draft_logins.ledger.find(row['environment_id'])
                if latest and latest['operation_id']!=work['id']:
                    _sync_remote_draft_marker(latest)
                    with login_manager._lock:
                        login_manager.sessions.pop(work['sid'],None)
                        if login_manager._name_locks.get(row['name'])==work['sid']:
                            login_manager._name_locks.pop(row['name'])
            return _login_response(login_manager._remote_draft_session(updated))
        except ValueError:
            raise HTTPException(409,'草稿代次、阶段或归属需要核对，请刷新列表并继续原操作') from None
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(503,'原节点草稿操作尚未完成，资料已保留，请重试或检查节点') from None


@app.get("/api/accounts/login-drafts")
def list_login_drafts() -> list[dict]:
    """仅为账号页展示未提交环境，不提供正式账号 ID 或凭据。

    :return: 草稿状态和受控操作许可
    """
    if not account_runtime:
        return []
    drafts = _login_drafts()
    result = []
    for row in drafts.rows():
        owner_lock = _oauth_owner_lock(row["name"])
        acquired = owner_lock.acquire(blocking=False)
        try:
            try:
                current = drafts.row(row["environment_id"])
                if not current:
                    continue
                initial_record = drafts.record(current)
            except (ValueError, KeyError, TypeError, OSError):
                # 单条私有记录损坏不能遮住其它账号；未知归属只展示，不开放清理。
                result.append(_unverified_login_draft(row))
                continue
            try:
                operation=_remote_draft_record(current)
            except Exception:
                value=_unverified_login_draft(current)
                try:
                    deleted=cluster_draft_logins.deletion(current['environment_id']) if cluster_draft_logins else None
                    if (deleted and deleted.scope.name==current['name'] and initial_record['phase']=='deleting'
                            and deleted.scope.draft_generation==initial_record['generation']):
                        value.update(generation=deleted.scope.draft_generation,state='deleting',can_delete=acquired,
                            node_id=initial_record.get('node_id'),message='节点清理已完成，请重试删除以收口中央记录')
                    elif drafts.unregistered(current):
                        value.update(generation=initial_record['generation'],state=initial_record['phase'],can_delete=acquired,
                            node_id=initial_record['node_id'],node_name=initial_record.get('node_name'),
                            message='准备登记尚未完成，可以删除草稿后重新配置')
                except Exception:
                    pass
                result.append(value)
                continue
            if operation is not None:
                if operation['phase']=='closed' and operation['saved_account_id'] is not None and initial_record['phase']!='submitting':
                    continue
                result.append(_remote_login_draft_summary(current,operation,acquired))
                continue
            pending = initial_record["phase"] == "submitting"
            if current["account_id"] is not None and not pending:
                continue
            message, allowed = "", True
            try:
                record = drafts.guard(current, allow_submitting=pending)
            except ValueError as error:
                record = initial_record
                message, allowed = str(error), False
            session = _draft_session(current)
            if session and allowed and record["phase"] != "deleting" and acquired:
                try:
                    _login_status_snapshot(session)
                except HTTPException as error:
                    if error.status_code == 410:
                        message = "原登录已过期，请重新登录"
                        session.phase = "ended"
                    else:
                        message, allowed = "暂时无法确认登录状态，请稍后重试", False
            phase = record["phase"]
            if pending:
                phase, message = "submitting", "账号保存尚未完成，请继续登录并重试提交"
            elif not allowed:
                phase = "reconcile"
            elif phase != "deleting":
                phase = session.phase if session else ("preparing" if login_manager.has_active_name(current["name"]) else
                    (phase if phase in ("cancelled", "ended") else "interrupted"))
            profile, _ = drafts.profile(current, record)
            container_status = "missing"
            if current["container_id"]:
                try:
                    container = account_runtime._container(current)
                    container.reload()
                    container_status = container.status
                except NotFound:
                    pass
                except Exception:
                    message, allowed, phase = "无法确认专属容器归属，请检查环境", False, "reconcile"
                    container_status = "unknown"
            if not acquired:
                # 初始化/提交可持续较久；列表只读快照，不等待操作锁或改写会话状态。
                message, allowed = "登录操作进行中，请稍候刷新", False
            can_reconcile = False
            if acquired and not pending and phase == "reconcile":
                try:
                    drafts.recovery_record(current, record["generation"])
                    can_reconcile = True
                except Exception:
                    # 网络状态未知只禁用该草稿恢复，不能遮住其它账号列表。
                    pass
            result.append({"draft_id": current["environment_id"], "environment_id": current["environment_id"],
                "name": current["name"], "generation": record["generation"], "state": phase,
                "session_id": session.sid if session else None,
                "reconnectable": bool(session and session.phase == "authorizing"),
                "credentials_ready": bool(session and session.phase == "ready_to_submit"),
                "credentials_present": (profile / ".credentials.json").is_file(),
                "container_status": container_status, "message": message,
                "can_resume": allowed and phase not in ("preparing", "deleting") and bool(session or (profile / ".credentials.json").is_file()),
                "can_restart": allowed and phase not in ("preparing", "deleting", "submitting"),
                "can_delete": allowed and phase not in ("preparing", "submitting"),
                "can_reconcile": can_reconcile, **drafts.proxy_summary(current)})
        finally:
            if acquired:
                owner_lock.release()
    return result


def _require_login_draft(environment_id: str, generation: str) -> tuple[LoginDraftStore, dict, dict]:
    drafts = _login_drafts()
    row = drafts.row(environment_id)
    if not row:
        raise HTTPException(404, "登录草稿已不存在")
    record = drafts.guard(row, generation)
    if record["phase"] == "deleting":
        raise ValueError("草稿正在清理，请先完成删除")
    return drafts, row, record


@app.post("/api/accounts/login-drafts/{environment_id}/reconcile")
def reconcile_login_draft(environment_id: str, body: LoginDraftActionIn) -> dict:
    """受控恢复未绑定草稿，保留 HOME 和未提交授权产物。

    :param environment_id: 原草稿环境 ID
    :param body: 页面读取的草稿代次
    :return: 对账完成；冲突或未知结果保持保护
    """
    drafts = _login_drafts()
    row = drafts.row(environment_id)
    if not row:
        raise HTTPException(404, "草稿已不存在")
    remote=_remote_login_draft_action(row,body.generation,'reconcile')
    if remote is not None:
        return remote
    try:
        with _oauth_owner_lock(row["name"]), _profile_lock(row["name"]), account_runtime.environment_lock(environment_id):
            row = drafts.row(environment_id)
            if not row:
                raise ValueError("草稿已不存在")
            drafts.recovery_record(row, body.generation)
            account_runtime.maintenance(environment_id, "reconcile")
        # 收口方法自行取得非重入 owner 锁，代次在内部再次核对。
        login_manager.cleanup_reconciled(environment_id)
        return {"ok": True}
    except (ValueError, KeyError, TypeError):
        raise HTTPException(409, "草稿有活动工作、保存意图或归属冲突，请刷新或查看环境") from None
    except Exception:
        raise HTTPException(503, "恢复检查尚未完成，草稿与产物已保留，请重试") from None


@app.post("/api/accounts/login-drafts/{environment_id}/resume")
def resume_login_draft(environment_id: str, body: LoginDraftActionIn) -> dict:
    """继续活跃原会话，或验证重启后保留的凭据后提供提交入口。

    :param environment_id: 固定草稿环境
    :param body: 页面草稿代次
    :return: 可恢复的会话信息；不返回代理密码
    """
    drafts = _login_drafts()
    row = drafts.row(environment_id)
    if not row:
        raise HTTPException(404, "登录草稿已不存在")
    remote=_remote_login_draft_action(row,body.generation,'resume')
    if remote is not None:
        return remote
    with _oauth_owner_lock(row["name"]), _profile_lock(row["name"]):
        try:
            row = drafts.row(environment_id)
            if not row:
                raise HTTPException(404, "登录草稿已不存在")
            record = drafts.guard(row, body.generation, allow_submitting=True)
            if record["phase"] == "deleting":
                raise ValueError("草稿正在清理，请先完成删除")
            pending = record["phase"] == "submitting"
            session = _draft_session(row)
            if session:
                if record.get("sid") != session.sid:
                    # 兼容升级前只有内存会话的环境，继续时补齐当前登录的持久归属。
                    record = drafts.save(row, sid=session.sid, generation=uuid.uuid4().hex, phase=session.phase,
                        version=session.version, home=session.home, created_at=session.created_at)
                session.environment_id, session.draft_generation = environment_id, record["generation"]
                _login_status_snapshot(session)
                return _login_response(session)
            profile, home = drafts.profile(row, record)
            if not (profile / ".credentials.json").is_file():
                raise ValueError("原登录已中断且没有凭据，请选择重新登录")
            account = drafts.account(row)
            version, source = _resolve_account_cli_version(account, record.get("version"))
            if not _CLAUDE_CODE_VERSION_RE.fullmatch(version):
                raise ValueError("草稿 CLI 版本无效")
            if not record.get("version"):
                # 先持久化旧草稿的兼容回填，即使恢复失败也不能随下次默认值漂移。
                record = drafts.save(row, version=version, version_source="legacy-" + source)
            sid = uuid.uuid4().hex[:12]
            _, container = account_runtime.recover_login(sid, account, version, home)
            session = LoginSession(sid, row["name"], container.id, container.id, {}, profile, home != "/home/node", version)
            session.home, session.version = home, version
            session.environment_id, session.draft_generation = environment_id, uuid.uuid4().hex
            session.phase = "submitting" if pending else "ready_to_submit"
            with login_manager._lock:
                login_manager.sessions[sid] = session
                login_manager._name_locks[session.name] = sid
            drafts.save(row, sid=sid, generation=session.draft_generation, phase=session.phase,
                version=version, home=home, created_at=session.created_at)
            if not login_manager.auth_status(sid).get("loggedIn"):
                if not pending:
                    login_manager.cleanup(sid)
                raise ValueError("保留产物未通过 CLI 认证检查，请重新登录")
            return _login_response(session)
        except ValueError as error:
            raise HTTPException(409, str(error)) from None
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(503, "暂时无法继续登录，草稿和产物已保留，请重试或检查环境") from None


@app.post("/api/accounts/login-drafts/{environment_id}/restart")
def restart_login_draft(environment_id: str, body: LoginDraftActionIn) -> dict:
    """在原固定环境重新授权，明确创建新 SID 和草稿代次。

    :param environment_id: 原草稿环境
    :param body: 页面草稿代次
    :return: 新登录终端信息
    """
    drafts = _login_drafts()
    row = drafts.row(environment_id)
    if not row:
        raise HTTPException(404, "登录草稿已不存在")
    remote=_remote_login_draft_action(row,body.generation,'restart')
    if remote is not None:
        return remote
    with _oauth_owner_lock(row["name"]), _profile_lock(row["name"]):
        try:
            drafts, row, record = _require_login_draft(environment_id, body.generation)
            account = drafts.account(row)
            session = _draft_session(row)
            if session:
                login_manager.cleanup(session.sid)
            proxy = {"scheme": account["upstream_proxy_scheme"], "host": account["upstream_socks5_host"],
                "port": account["upstream_socks5_port"], "user": account["upstream_socks5_user"], "pass": account["upstream_socks5_pass"]}
            session = login_manager.start(row["name"], proxy, True, account["timezone"], record.get("version"))
            return _login_response(session)
        except ValueError as error:
            raise HTTPException(409, str(error)) from None
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(503, "重新登录尚未完成，草稿仍保留，请重试或检查环境") from None


@app.delete("/api/accounts/login-drafts/{environment_id}")
def delete_login_draft(environment_id: str, generation: str) -> dict:
    """完整删除未提交草稿，失败保留可重试状态。

    :param environment_id: 专属固定环境 ID
    :param generation: 页面看到的草稿代次
    :return: 仅完整清理或已经不存在时返回 ok
    """
    drafts = _login_drafts()
    try:
        row = drafts.row(environment_id)
        if row:
            remote=_remote_login_draft_action(row,generation,'delete')
            if remote is not None:
                return remote
            with _oauth_owner_lock(row["name"]), _profile_lock(row["name"]):
                drafts.delete(row, generation, login_manager)
        return {"ok": True}
    except ValueError as error:
        raise HTTPException(409, str(error)) from None
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, "清理未完成，草稿已保留，请刷新列表后重试删除") from None


@app.post("/api/accounts/login/start")
def login_start(body: LoginStartIn):
    """启动一个 OAuth 引导会话；前端拿到 session_id 后开 WS 拿 PTY"""
    if not login_manager:
        raise HTTPException(500, "登录管理器尚未就绪")
    with _oauth_owner_lock(body.name):
        conn = get_db()
        try:
            bound = conn.execute(
                "SELECT * FROM accounts WHERE name=? AND deleted_at IS NULL",
                (body.name,),
            ).fetchone()
        finally:
            conn.close()
        remote=bool(bound and _remote_account_logins(dict(bound)) is not None)
        if bound and body.node_id is not None:
            raise HTTPException(409,'已有账号请使用原节点登录或节点迁移入口')
        if remote and not body.force_reauth:
            raise HTTPException(409,'已有节点账号需要使用明确重授权入口')
        if bound and (bound["cc2api_account_id"] is not None or remote):
            if not account_runtime or not body.force_reauth:
                raise HTTPException(409, "已绑定账号须使用 v3 的显式重授权入口")
            # 关联重授权不接受顺便改代理/时区，继续沿用权威关联配置。
            body = LoginStartIn(name=body.name, force_reauth=True, timezone=bound["timezone"],
                **{key: bound[key] for key in ("upstream_proxy_scheme", "upstream_socks5_host", "upstream_socks5_port", "upstream_socks5_user", "upstream_socks5_pass")})
        if bound and not remote:
            _require_oauth_owner_transition_idle(dict(bound))
        try:
            proxy_scheme = _normalize_upstream_proxy_scheme(body.upstream_proxy_scheme)
            timezone = _normalize_account_timezone(body.timezone)
            session = login_manager.start(
                body.name,
                {
                    "scheme": proxy_scheme,
                    "host": body.upstream_socks5_host,
                    "port": body.upstream_socks5_port,
                    "user": body.upstream_socks5_user,
                    "pass": body.upstream_socks5_pass,
                },
                body.force_reauth,
                timezone,
                **({'node_id':body.node_id} if body.node_id is not None else {}),
            )
        except ValueError as e:
            raise HTTPException(400, str(e))
        except Exception as e:
            if body.node_id is not None:
                raise HTTPException(503,'节点登录准备尚未确认，草稿已保留，请刷新列表并恢复检查') from None
            raise HTTPException(500, f"启动登录会话失败：{e}")
    return _login_response(session)


def _send_login_code(sid: str, body: LoginCodeIn) -> dict:
    session = login_manager.get(sid) if login_manager else None
    if not account_runtime or not session:
        raise HTTPException(404, "原登录会话不可用，发送结果不能确认")
    with _oauth_owner_lock(session.name):
        if login_manager.get(sid) is not session:
            raise HTTPException(404, "原登录会话已结束，发送结果不能确认")
        if session.remote_operation:
            try:
                return _remote_session_logins(session).code(session.remote_operation,body.request_id,body.code)
            except Exception:
                try:
                    return _remote_session_logins(session).code_receipt(session.remote_operation,body.request_id)
                except Exception:
                    return {'request_id':body.request_id,'status':'uncertain','message':'发送结果未知，请查询原回执并检查CLI'}
        if body.request_id in session.code_receipts:
            return dict(session.code_receipts[body.request_id])
        if session.phase != "authorizing" or time.time() >= session.created_at + int(os.environ.get("V3_LOGIN_TTL_SECONDS", "1800")):
            raise HTTPException(409, "原登录已结束或过期，授权码未发送")
        if len(session.code_receipts) >= 32:
            raise HTTPException(409, "本会话发送次数已达上限，请检查登录状态")
        if session.environment_id:
            drafts = _login_drafts()
            row = drafts.row(session.environment_id)
            if not row:
                raise HTTPException(409, "草稿已不存在，授权码未发送")
            try:
                drafts.guard(row, session.draft_generation)
            except ValueError:
                raise HTTPException(409, "草稿正在保存、清理或已换代，授权码未发送") from None
        receipt = {"request_id": body.request_id, "status": "sending", "message": "正在发送授权码"}
        session.code_receipts[body.request_id] = receipt
        try:
            account_runtime.send_login_code(session, body.request_id, body.code.strip())
            receipt.update(status="delivered", message="已送到 CLI，等待认证检查；这不代表登录成功")
        except ValueError:
            receipt.update(status="rejected", message="原登录终端或环境不可用，授权码未发送，请刷新状态")
        except Exception:
            receipt.update(status="uncertain", message="发送结果未知，请查询本次回执并检查 CLI，勿重复发送")
        return dict(receipt)


@app.post("/api/accounts/login/{sid}/code")
async def login_code(sid: str, request: Request, response: Response) -> dict:
    """有界接收授权码，返回不包含秘密的投递回执。

    :param sid: 原登录会话
    :param request: 含请求标识与授权码的正文
    :param response: 禁止缓存回执
    :return: 本次投递状态；验证失败只返回固定说明
    """
    response.headers["Cache-Control"] = "no-store"
    payload = bytearray()
    async for chunk in request.stream():
        if len(payload) + len(chunk) > 65536:
            raise HTTPException(413, "授权码请求过长，未发送")
        payload.extend(chunk)
    try:
        body = LoginCodeIn.model_validate(json.loads(payload))
        if (not re.fullmatch(r"[a-f0-9]{32}", body.request_id) or not 1 <= len(body.code.strip()) <= 8192
            or any(ord(character) < 32 or ord(character) == 127 for character in body.code)):
            raise ValueError
    except (ValueError, TypeError, ValidationError):
        raise HTTPException(422, "请输入完整授权码；不允许空码、控制字符或超长内容") from None
    finally:
        payload.clear()
    return await asyncio.to_thread(_send_login_code, sid, body)


@app.get("/api/accounts/login/{sid}/code/{request_id}")
def login_code_receipt(sid: str, request_id: str, response: Response) -> dict:
    """查询已有回执，绝不重新注入授权码。

    :param sid: 原登录会话
    :param request_id: 原投递请求标识
    :param response: 禁止缓存回执
    :return: 已有投递状态；无回执时不能推断未发送
    """
    response.headers["Cache-Control"] = "no-store"
    session = login_manager.get(sid) if login_manager else None
    if not session or not re.fullmatch(r"[a-f0-9]{32}", request_id):
        raise HTTPException(404, "原回执不可查，发送结果未知，请检查 CLI 状态")
    with _oauth_owner_lock(session.name):
        if session.remote_operation:
            try:
                return _remote_session_logins(session).code_receipt(session.remote_operation,request_id)
            except Exception:
                raise HTTPException(503,'原回执暂不可查，发送结果未知，请检查CLI状态') from None
        receipt = session.code_receipts.get(request_id) if login_manager.get(sid) is session else None
        if receipt is None:
            raise HTTPException(404, "原回执不可查，发送结果未知，请检查 CLI 状态")
        return dict(receipt)


@app.get("/api/accounts/login/{sid}/status")
def login_status(sid: str, response: Response) -> dict:
    """提供不含凭据的登录状态与实际授权链接。

    :param sid: 当前登录会话
    :param response: 设置禁止缓存的响应
    :return: 登录阶段、可重连性与已验证链接
    """
    response.headers["Cache-Control"] = "no-store"
    session = login_manager.get(sid) if login_manager else None
    if not session:
        completed = login_manager.completed.get(sid) if login_manager else None
        if completed and completed["expires_at"] > time.time():
            return {"phase": "committed", "reconnectable": False, "authorization_url": None}
        raise HTTPException(404, "登录会话已结束或过期，请重新授权")
    with _oauth_owner_lock(session.name):
        if login_manager.get(sid) is not session:
            raise HTTPException(404, "登录会话已结束，请刷新账号列表")
        return _login_status_snapshot(session)


def _login_status_snapshot(session: LoginSession) -> dict:
    if session.remote_operation:
        try:
            value=_remote_session_logins(session).status(session.remote_operation)
        except Exception:
            raise HTTPException(503,'暂时无法读取原节点登录状态，请稍后重试') from None
        if session.draft_generation is not None and value['phase']=='committed':
            drafts=_login_drafts()
            if drafts._path(session.environment_id).exists():
                row=drafts.row(session.environment_id)
                marker=drafts.record(row)
                if marker.get('sid')!=session.sid or marker['generation']!=session.draft_generation or marker['phase']!='submitting':
                    raise HTTPException(409,'原草稿保存标记需要核对，请保留原资料')
                # Node和中央首次事务已完成；尾段标记清理仍由同一提交重试，页面继续保留保存入口。
                value={**value,'phase':'submitting','credentials_ready':True,'reconnectable':False}
        session.phase=value['phase']
        session.authorization_url=value.get('authorization_url')
        value['restartable']=value['phase']=='ended'
        value['message']={'preparing':'节点正在准备原登录','authorizing':'终端正在等待授权',
            'ready_to_submit':'CLI认证检查通过，可以提交保存','submitting':'新授权保存待确认，请重试原提交',
            'committed':'登录已完成','ended':'原登录已结束，请重新登录'}.get(value['phase'],'原登录需要核对')
        return value
    expires_at = session.created_at + int(os.environ.get("V3_LOGIN_TTL_SECONDS", "1800"))
    if session.phase in ("authorizing", "ended", "ready_to_submit") and time.time() >= expires_at:
        raise HTTPException(410, "登录会话已过期，请从账号列表继续或重新授权")
    ready = not account_runtime and (session.profile_dir / ".credentials.json").is_file()
    if account_runtime and session.phase in ("authorizing", "ended", "ready_to_submit"):
        try:
            if (session.profile_dir / ".credentials.json").is_file():
                ready = bool(login_manager.auth_status(session.sid).get("loggedIn"))
            if ready:
                session.phase = "ready_to_submit"
            elif session.phase == "ready_to_submit":
                session.phase = "ended"
            elif session.phase == "authorizing":
                session.authorization_url = authorization_url(account_runtime.capture_login_pane(session)) or session.authorization_url
                if not account_runtime.login_terminal_alive(session):
                    session.phase = "ended"
        except ValueError:
            session.phase = "ended"
        except Exception:
            raise HTTPException(503, "暂时无法读取登录终端，请稍后重试") from None
    if session.phase != "authorizing":
        session.authorization_url = None
    if session.environment_id:
        drafts = _login_drafts()
        row = drafts.row(session.environment_id)
        if row:
            record = drafts.guard(row, session.draft_generation, allow_submitting=session.phase == "submitting")
            if record["phase"] == "deleting":
                raise HTTPException(409, "草稿正在清理")
            drafts.save(row, phase=session.phase)
    message = {"authorizing": "终端正在等待授权", "ended": "登录终端已结束，请重新登录",
        "ready_to_submit": "CLI 认证检查通过，可以提交保存", "submitting": "凭据同步待确认，可重试提交或在环境页对账",
        "committed": "登录已完成"}.get(session.phase, "登录会话已结束")
    return {"phase": session.phase, "credentials_ready": ready, "expires_at": expires_at,
        "reconnectable": bool(account_runtime) and session.phase == "authorizing",
        "authorization_url": session.authorization_url, "message": message,
        "restartable": session.phase == "ended"}


async def _remote_login_ws(websocket: WebSocket, session: LoginSession) -> None:
    """经独立SSH连接原登录PTY，输入未知沿原回执核对。

    :param websocket: 已通过原管理鉴权的浏览器连接。
    :param session: 具体持久Node登录会话。
    :return: None；浏览器断线只关闭attach。
    """
    raw=None
    tasks=[]
    loop=asyncio.get_running_loop()
    opening_lock=threading.Lock()
    opening_handles={}
    detached=threading.Event()

    def open_original():
        handle=_remote_session_logins(session).open(session.remote_operation)
        with opening_lock:
            abandoned=detached.is_set()
            if not abandoned:
                opening_handles['handle']=handle
        if abandoned:
            handle.close()
            return None
        return handle

    async def output():
        while session.phase in ('preparing','authorizing') and time.time()<session.remote_expires_at:
            try:
                data=await asyncio.wait_for(loop.sock_recv(raw,4096),timeout=1)
            except asyncio.TimeoutError:
                continue
            if not data:
                return
            await websocket.send_bytes(data)

    async def incoming():
        while time.time()<session.remote_expires_at:
            message=await websocket.receive()
            if message['type']=='websocket.disconnect':
                return
            if session.phase not in ('preparing','authorizing'):
                return
            text=message.get('text')
            if not text:
                continue
            if len(text.encode())>32768:
                raise ValueError('登录终端输入帧超过上限')
            try:
                event=json.loads(text)
            except ValueError:
                continue
            if not isinstance(event,dict):
                continue
            if event.get('type')=='ping':
                await websocket.send_json({'type':'pong'})
            elif event.get('type')=='resize':
                await asyncio.to_thread(raw.resize,int(event.get('rows') or 36),int(event.get('cols') or 120))
            elif event.get('type')=='input':
                data=event.get('data')
                if isinstance(data,str) and data:
                    encoded=data.encode()
                    if len(encoded)>16384:
                        raise ValueError('登录终端单次输入超过上限')
                    await asyncio.to_thread(raw.send,encoded)

    try:
        raw=await asyncio.to_thread(open_original)
        if raw is None:
            return
        session.phase='authorizing'
        tasks=[asyncio.create_task(output()),asyncio.create_task(incoming())]
        done,_=await asyncio.wait(tasks,return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    except WebSocketDisconnect:
        pass
    except Exception:
        if websocket.client_state==WebSocketState.CONNECTED:
            try:
                await websocket.send_json({'type':'error','msg':'原节点登录终端连接已结束，请查询状态后重连'})
            except Exception:
                pass
    finally:
        for task in tasks:
            task.cancel()
        try:
            await asyncio.gather(*tasks,return_exceptions=True)
        finally:
            # ASGI取消可能发生在等待开连接或等待pump收口时，持久保存清理责任。
            with opening_lock:
                detached.set()
                handle=opening_handles.pop('handle',None)
            if handle is not None:
                handle.close()
        if websocket.client_state==WebSocketState.CONNECTED:
            try:
                await websocket.close()
            except Exception:
                pass


@app.websocket("/api/accounts/login/ws/{sid}")
async def login_ws(websocket: WebSocket, sid: str):
    """PTY 桥：把 worker 里 `claude auth login` 的 PTY 双向接到浏览器 xterm"""
    if V3_ENABLED and not _v3_websocket_authorized(websocket):
        await websocket.close(code=4401)
        return
    await websocket.accept()
    if not login_manager:
        await websocket.close(code=4500)
        return
    session = login_manager.get(sid)
    if not session:
        await websocket.send_text(json.dumps(
            {"type": "error", "msg": "session not found"}))
        await websocket.close(code=4004)
        return
    if session.remote_operation:
        await _remote_login_ws(websocket,session)
        return
    if session.phase != "authorizing" or time.time() >= session.created_at + int(os.environ.get("V3_LOGIN_TTL_SECONDS", "1800")):
        await websocket.close(code=4404)
        return

    api = login_manager.client.api
    try:
        execution = await asyncio.to_thread(api.exec_create,
            session.worker_id,
            (["tmux", "-S", f"/tmp/v3-login-{sid}.sock", "attach-session", "-d", "-t", sid]
             if account_runtime else ["claude", "auth", "login"]),
            stdin=True,
            tty=True,
            user="1000" if account_runtime else WORKER_USER,
            environment=_claude_exec_env(session.sidecar_id is not None, {
                "TERM": "xterm-256color",
                "COLUMNS": "120",
                "LINES": "36",
            }),
            workdir=session.home,
        )
        exec_id = execution["Id"]
        sock = await asyncio.to_thread(api.exec_start,
            exec_id, detach=False, tty=True,
            stream=False, socket=True, demux=False,
        )
    except Exception:
        await websocket.send_text(json.dumps(
            {"type": "error", "msg": "暂时无法连接登录终端，请重连或检查环境状态"}))
        await websocket.close(code=4500)
        return

    raw = getattr(sock, "_sock", None) or sock
    try:
        raw.setblocking(False)
    except Exception:
        pass

    loop = asyncio.get_event_loop()
    closed = asyncio.Event()

    async def pump_container_to_ws():
        """worker PTY → ws (binary)"""
        try:
            while not closed.is_set() and session.phase == "authorizing":
                try:
                    data = await asyncio.wait_for(
                        loop.sock_recv(raw, 4096), timeout=1.0
                    )
                except asyncio.TimeoutError:
                    continue
                if not data:
                    break
                if websocket.client_state != WebSocketState.CONNECTED:
                    break
                await websocket.send_bytes(data)
        except Exception:
            pass
        finally:
            closed.set()

    async def pump_ws_to_container():
        """ws → worker PTY (text json msg or binary)"""
        try:
            while not closed.is_set():
                msg = await websocket.receive()
                if msg["type"] == "websocket.disconnect":
                    break
                if session.phase != "authorizing":
                    break
                if msg.get("bytes"):
                    if not account_runtime:
                        await loop.sock_sendall(raw, msg["bytes"])
                    continue
                txt = msg.get("text")
                if not txt:
                    continue
                # text 消息约定 JSON：{type:input|resize, ...}
                try:
                    ev = json.loads(txt)
                except json.JSONDecodeError:
                    if not account_runtime:
                        await loop.sock_sendall(raw, txt.encode())
                    continue
                if not isinstance(ev, dict) or session.phase != "authorizing":
                    continue
                if ev.get("type") == "ping":
                    await websocket.send_text(json.dumps({"type": "pong"}))
                elif ev.get("type") == "resize":
                    try:
                        await asyncio.to_thread(api.exec_resize,
                            exec_id,
                            height=int(ev.get("rows") or 36),
                            width=int(ev.get("cols") or 120),
                        )
                    except Exception:
                        pass
                elif ev.get("type") == "input":
                    data = ev.get("data")
                    if isinstance(data, str) and data:
                        # 独立授权码输入框负责可见回执；终端仍需透传其它 CLI 确认和选择。
                        await loop.sock_sendall(raw, data.encode())
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            closed.set()

    pumps = [asyncio.create_task(pump_container_to_ws()), asyncio.create_task(pump_ws_to_container())]
    try:
        # 任一方向结束即关闭 attach；gather 两条永久等待会遗留半开连接。
        await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for pump in pumps:
            pump.cancel()
        await asyncio.gather(*pumps, return_exceptions=True)
        try:
            raw.close()
        except Exception:
            pass
        if websocket.client_state == WebSocketState.CONNECTED:
            try:
                await websocket.close()
            except Exception:
                pass


@app.post("/api/accounts/login/{sid}/commit")
def login_commit(sid: str, body: LoginStartIn):
    """与草稿删除、取消和重登互斥地校验并保存登录。

    :param sid: 本次登录会话
    :param body: 账号名及原登录配置
    :return: 已保存账号的结果，不含凭据
    """
    session = login_manager.get(sid) if login_manager else None
    with _oauth_owner_lock(session.name if session else body.name):
        return _login_commit_locked(sid, body)


def _login_commit_locked(sid: str, body: LoginStartIn):
    if not login_manager:
        raise HTTPException(500)
    session = login_manager.get(sid)
    if not session:
        completed = login_manager.completed.get(sid)
        if completed and completed["expires_at"] > time.time() and completed["result"]["name"] == body.name:
            return completed["result"]
        raise HTTPException(404, "session not found")
    if session.name != body.name:
        raise HTTPException(400, "name mismatch with session")
    if session.remote_operation:
        try:
            result=_remote_session_logins(session).commit(session.remote_operation,owner_locked=True)
            if session.draft_generation is not None:
                drafts=_login_drafts()
                path=drafts._path(session.environment_id)
                if path.exists():
                    row=drafts.row(session.environment_id)
                    marker=drafts.record(row)
                    if marker.get('sid')!=session.sid or marker['generation']!=session.draft_generation:
                        raise ValueError('原节点草稿保存标记归属已经变化')
                    path.unlink()
            session.phase,session.committed='committed',True
            with login_manager._lock:
                login_manager.completed[sid]={'result':result,'expires_at':time.time()+1800}
                if login_manager._name_locks.get(session.name)==sid:
                    login_manager._name_locks.pop(session.name)
            return result
        except ValueError:
            raise HTTPException(409,'原节点重授权需要核对，请检查状态后重试原提交') from None
        except Exception:
            raise HTTPException(503,'原节点新授权保存尚未确认，暂存和维护已保留，请重试原提交') from None
    if account_runtime and session.binding_id is not None:
        try:
            return login_manager.commit_bound(session)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        except ConnectionError:
            raise HTTPException(503, "凭据同步结果尚未确认，请重试提交；暂存和维护门禁已保留") from None
        except Exception:
            raise HTTPException(500, "重授权未完成，请重试提交或在环境页对账") from None
    if session.environment_id:
        try:
            drafts = _login_drafts()
            row = drafts.row(session.environment_id)
            if not row:
                raise ValueError("原登录草稿已不存在")
            record = drafts.record(row)
            if record.get("sid") != sid or record["generation"] != session.draft_generation:
                raise ValueError("登录草稿已换代")
            drafts.guard(row, session.draft_generation, allow_submitting=record["phase"] == "submitting")
            body = LoginStartIn(**drafts.account(row))
        except ValueError as error:
            raise HTTPException(409, str(error)) from None
    conn = get_db()
    try:
        bound = conn.execute(
            "SELECT id FROM accounts WHERE name=? AND deleted_at IS NULL "
            "AND cc2api_account_id IS NOT NULL",
            (session.name,),
        ).fetchone()
    finally:
        conn.close()
    if bound:
        raise HTTPException(409, "账号已绑定 cc2api，请先解绑后再提交重授权")
    try:
        proxy_scheme = _normalize_upstream_proxy_scheme(body.upstream_proxy_scheme)
        timezone = _normalize_account_timezone(body.timezone)
    except ValueError as e:
        raise HTTPException(400, str(e))

    # 撞 in-flight run 直接拒绝:此时若 commit 继续往下走会清 telemetry/backups,
    # 与正在跑的 run 复制 profile 的窗口发生竞态。让用户主动决定何时重登。
    # 首次登录场景下 account 还没入库,COUNT 必为 0,自然通过。
    name = session.name
    conn = get_db()
    try:
        inflight = conn.execute(
            "SELECT COUNT(*) AS n FROM runs r "
            "JOIN accounts a ON r.account_id = a.id "
            "WHERE a.name = ? AND r.status IN ('queued','running','stopping','quota_wait')",
            (name,),
        ).fetchone()
    finally:
        conn.close()
    if inflight and inflight["n"] > 0:
        raise HTTPException(
            409,
            f"account '{name}' has {inflight['n']} in-flight run(s); "
            f"wait for them to finish or cancel before re-login",
        )
    if continue_manager:
        conn = get_db()
        try:
            account = conn.execute("SELECT id FROM accounts WHERE name=?", (name,)).fetchone()
        finally:
            conn.close()
        if account and continue_manager.has_active_account(account["id"]):
            raise HTTPException(409, "账号仍有继续对话会话，请先关闭再重新授权")

    try:
        status = login_manager.auth_status(sid)
    except KeyError:
        raise HTTPException(404, "session not found")
    except Exception as e:
        raise HTTPException(500, f"auth status check failed: {e}")
    if not status.get("loggedIn"):
        # 不清容器：让用户继续 retry。返回错误细节给前端展示。
        raise HTTPException(400, f"not logged in yet: {status}")

    if session.environment_id:
        # 本地保存也可能在 DB/HOME 之间中断；先记意图，取消/删除不得丢掉维护材料。
        drafts.save(row, phase="submitting")
        session.phase = "submitting"

    try:
        login_manager.persist_profile_files(sid)
        login_manager.persist_top_config(sid)
    except Exception as e:
        raise HTTPException(500, f"failed to persist claude profile: {e}")

    _persist_default_claude_settings(BENCH_DATA / "profiles" / name)
    _persist_default_claude_top_config(BENCH_DATA / "profiles" / name)

    # 清理 profile 残留遥测痕迹:OAuth 启动那次 claude 写到 telemetry/ 和
    # backups/ 的内容对后续 task run 无用,反而会被一路重放 → 入库前清掉。
    # 路径只用 session.name(_ACC_NAME_RE 已校验),且必须用 BENCH_DATA
    # (orchestrator 容器内路径),不能用 HOST_BENCH_DATA(那是给 docker daemon
    # 报告挂载点的宿主路径,在 orchestrator 容器里访问不到)。
    profile_dir = BENCH_DATA / "profiles" / name
    if not account_runtime:
        shutil.rmtree(profile_dir / "telemetry", ignore_errors=True)
        shutil.rmtree(profile_dir / "backups", ignore_errors=True)

    with _db_lock:
        conn = get_db()
        try:
            with conn:
                try:
                    restored_account_id = _infer_deleted_account_id(conn, name)
                    columns = (
                        "id, name, profile_path, upstream_proxy_scheme, "
                        "upstream_socks5_host, upstream_socks5_port, "
                        "upstream_socks5_user, upstream_socks5_pass, timezone, enabled, "
                        "warmup_quota_5h_limit_percent, warmup_quota_7d_limit_percent"
                    ) if restored_account_id is not None else (
                        "name, profile_path, upstream_proxy_scheme, "
                        "upstream_socks5_host, upstream_socks5_port, "
                        "upstream_socks5_user, upstream_socks5_pass, timezone, enabled, "
                        "warmup_quota_5h_limit_percent, warmup_quota_7d_limit_percent"
                    )
                    values_sql = "(?,?,?,?,?,?,?,?,?,?,?,?)" if restored_account_id is not None else "(?,?,?,?,?,?,?,?,?,?,?)"
                    values: tuple[object, ...]
                    base_values = (
                        name,
                        f"profiles/{name}",
                        proxy_scheme,
                        body.upstream_socks5_host,
                        body.upstream_socks5_port,
                        body.upstream_socks5_user,
                        body.upstream_socks5_pass,
                        timezone,
                        0 if session.environment_id else 1,
                        _DEFAULT_FIVE_HOUR_USAGE_LIMIT_PERCENT,
                        _DEFAULT_SEVEN_DAY_USAGE_LIMIT_PERCENT,
                    )
                    values = ((restored_account_id,) + base_values) if restored_account_id is not None else base_values
                    cur = conn.execute(
                        f"INSERT INTO accounts({columns}) VALUES{values_sql}",
                        values,
                    )
                    account_id = restored_account_id if restored_account_id is not None else cur.lastrowid
                except sqlite3.IntegrityError:
                    # 同名账号已存在 → 视为"重新登录"：覆盖代理配置，并重新启用账号。
                    if cluster_service:
                        try:
                            ClusterStore.require_account_restore(conn, name)
                        except ValueError as error:
                            raise HTTPException(409, str(error)) from None
                    conn.execute(
                        "UPDATE accounts SET profile_path=?, upstream_proxy_scheme=?, upstream_socks5_host=?, "
                        "upstream_socks5_port=?, upstream_socks5_user=?, "
                        "upstream_socks5_pass=?, timezone=?, enabled=?, deleted_at=NULL WHERE name=?",
                        (
                            f"profiles/{name}",
                            proxy_scheme,
                            body.upstream_socks5_host,
                            body.upstream_socks5_port,
                            body.upstream_socks5_user,
                            body.upstream_socks5_pass,
                            timezone,
                            0 if session.environment_id else 1,
                            name,
                        ),
                    )
                    r = conn.execute(
                        "SELECT id FROM accounts WHERE name=?", (name,)
                    ).fetchone()
                    account_id = r["id"]
                # 已完成显式重授权且没有活跃工作；旧身份的拒绝和游标不能污染新会话。
                conn.execute("DELETE FROM account_quota_states WHERE account_id=?", (account_id,))
                conn.execute("DELETE FROM quota_observation_cursors WHERE account_id=?", (account_id,))
        finally:
            conn.close()

    if account_runtime:
        if session.environment_id:
            drafts.save(row, saved_account_id=account_id)
        account_runtime.commit_login(session, account_id)
        if credential_ownership and session.force_reauth:
            credential_ownership.record_local_authorization(account_id, session.version)
        if session.environment_id:
            cleanup_home = record.get("cleanup_home") or (session.home if session.force_reauth else None)
            # HOME 已原子镜像成功；先更新恢复入口，清理暂存失败也能从主 HOME 重试。
            drafts.save(row, home="/home/node", cleanup_home=cleanup_home)
    login_manager.cleanup(sid)
    result = {
        "id": account_id,
        "name": name,
        "auth_method": status.get("authMethod"),
    }
    if account_runtime:
        result.update(cc2api_account_id=None, credentials_synced=False)
    if session.environment_id:
        if cleanup_home:
            if not re.fullmatch(r"/home/node/\.v3-login/[a-f0-9]{12}", cleanup_home):
                raise ValueError("暂存 HOME 归属无效，账号已保存但清理需检查")
            staged_profile, _ = drafts.profile(row, {"home": cleanup_home})
            drafts._safe_tree(staged_profile.parent, account_runtime._root(row) / "home" / ".v3-login")
            if staged_profile.parent.exists():
                shutil.rmtree(staged_profile.parent)
        with _db_lock:
            connection = get_db()
            try:
                with connection:
                    connection.execute("UPDATE accounts SET enabled=1 WHERE id=? AND name=? AND cc2api_account_id IS NULL AND deleted_at IS NULL", (account_id, name))
            finally:
                connection.close()
        _login_drafts()._path(session.environment_id).unlink(missing_ok=True)
    with login_manager._lock:
        login_manager.completed[sid] = {"result": result, "expires_at": time.time() + 1800}
    return result


@app.delete("/api/accounts/login/{sid}")
def login_cancel(sid: str):
    """放弃登录：停容器 + 清状态。可重复调用幂等。"""
    if login_manager:
        session = login_manager.get(sid)
        if session:
            with _oauth_owner_lock(session.name):
                if session.remote_operation:
                    try:
                        login_manager.cleanup(sid)
                    except Exception:
                        raise HTTPException(503,'原节点登录清理仍需核对，材料和维护门禁已保留') from None
                    return {"ok": True}
                if session.binding_id is not None and session.commit_context["path"].exists():
                    account_runtime.reconcile(session.commit_context["environment_id"])
                    if session.commit_context["path"].exists():
                        raise HTTPException(409, "提交结果仍需对账，暂存凭据和维护门禁已保留")
                if session.environment_id:
                    drafts = _login_drafts()
                    row = drafts.row(session.environment_id)
                    if row and drafts.record(row)["phase"] == "submitting":
                        raise HTTPException(409, "账号保存尚未完成，请先重试提交，不能取消并丢弃产物")
                try:
                    login_manager.cleanup(sid)
                except Exception:
                    raise HTTPException(503, "取消清理未完成，草稿与产物已保留；请刷新账号列表后恢复检查") from None
    return {"ok": True}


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


@app.get("/api/topics")
def list_topics():
    """列出未删除 topic。"""
    return list_topic_rows()


@app.post("/api/topics")
def create_topic(body: TopicIn):
    """新增一个 topic，持久化到 SQLite。"""
    try:
        followups_json = encode_followups(body.followups) if body.followups is not None else None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    with _db_lock:
        conn = get_db()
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


@app.put("/api/topics/{topic_id}")
def update_topic(topic_id: int, body: TopicIn):
    """更新 topic 基本信息。"""
    try:
        followups_json = encode_followups(body.followups) if body.followups is not None else None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    with _db_lock:
        conn = get_db()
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


@app.delete("/api/topics/{topic_id}")
def delete_topic(topic_id: int):
    """软删除 topic，保留历史 task/run 引用。"""
    with _db_lock:
        conn = get_db()
        try:
            with conn:
                cur = conn.execute(
                    "UPDATE topics SET deleted_at=?, enabled=0, updated_at=julianday('now') "
                    "WHERE id=? AND deleted_at IS NULL",
                    (time.time(), topic_id),
                )
                if cur.rowcount == 0:
                    raise HTTPException(404, "topic not found")
        finally:
            conn.close()
    return {"ok": True}


# ---------- tasks ----------
# ---------- 项目迭代 ----------
class ProjectIterationBatchIn(BaseModel):
    """创建独立项目批次的输入。

    :param account_id: 运行账号。
    :param name: 批次名称。
    :param project_keys: 所选项目，省略时选择全部。
    :param scenario_entries: 按项目／场景选择的固定入口，省略时使用冻结默认入口。
    :param concurrency: 同账号并发，省略时按有效容量取默认值。
    :param active_projects: 活动项目池容量。
    :param rotation_steps: 连续验收通过后轮换的步数。
    :param steps_per_plan: 逻辑计划的任务数；旧策略 2 在同一 CLI 中推进。
    :param timeout_sec: 单次候选执行上限；旧策略 2 覆盖整个 CLI 计划。
    :param task_budget_sec: 新场景任务跨执行的累计工作预算。
    :param review_timeout_sec: 同模型每次逻辑评审的累计工作上限。
    :param review_budget_sec: 新场景任务全部轮次的累计评审预算。
    :param interval_min_sec: 两次计划补位的随机间隔下限。
    :param interval_max_sec: 两次计划补位的随机间隔上限。
    """
    account_id: StrictInt
    name: StrictStr = "项目迭代批次"
    project_keys: Optional[list[StrictStr]] = None
    scenario_entries: Optional[dict[StrictStr,dict[StrictStr,StrictStr]]] = None
    concurrency: Optional[StrictInt] = None
    active_projects: StrictInt = 3
    rotation_steps: StrictInt = 5
    steps_per_plan: StrictInt = 2
    timeout_sec: StrictInt = 1800
    task_budget_sec: StrictInt = 1800
    review_timeout_sec: StrictInt = 180
    review_budget_sec: StrictInt = 720
    interval_min_sec: StrictInt = 0
    interval_max_sec: StrictInt = 0

    model_config = ConfigDict(extra="forbid")


def _project_manager(*, require_catalog: bool = False, writable: bool = False) -> ProjectIterationManager:
    """取得可用的 v3 项目迭代能力。

    :param require_catalog: 新目录准入是否必须就绪；历史读取不依赖它。
    :param writable: 是否修改旧批次；新 Projects 启用时仅允许读取历史。
    :return: 项目管理器；不可用时返回明确的 HTTP 错误。
    """
    if not project_iterations:
        raise HTTPException(503, project_iteration_error or "项目迭代需要 v3 固定账号运行环境")
    if writable and PROJECTS_AGENT_ENABLED:
        raise HTTPException(409, '旧项目批次已归入只读历史，请在 Pi Projects 中开始新工作')
    if require_catalog and project_iterations.library is None:
        raise HTTPException(503, project_iteration_error or "当前项目内容库不可用，历史批次仍可读取")
    return project_iterations


@app.get("/api/project-catalog")
def project_catalog() -> dict:
    """浏览预置项目和固定基线版本。@return 公开项目摘要。"""
    return _project_manager(require_catalog=True).catalog()


@app.get("/api/project-catalog/{key}")
def project_catalog_entry(key: str) -> dict:
    """读取一条项目路线。@param key 项目标识。@return 不含参考实现的路线。"""
    project = _project_manager(require_catalog=True).library.projects.get(key)
    if project is None:
        raise HTTPException(404, "项目不存在")
    return project.summary(include_steps=True)


@app.post("/api/project-iteration-batches")
def create_project_iteration_batch(body: ProjectIterationBatchIn) -> dict:
    """创建尚未投放的独立批次。@param body 账号与项目选择。@return 批次详情。"""
    try:
        policy = body.model_dump(exclude={"account_id", "name", "project_keys", "scenario_entries"}, exclude_unset=True)
        if policy.get('concurrency', 1) is None:
            policy.pop('concurrency')
        return _project_manager(require_catalog=True, writable=True).create_batch(body.account_id, body.name, body.project_keys, policy, body.scenario_entries)
    except ValueError as error:
        raise HTTPException(400, str(error))


@app.get("/api/project-iteration-batches")
def list_project_iteration_batches() -> list[dict]:
    """读取自动批次列表。@return 不包含账号身份材料的列表。"""
    return _project_manager().batches()


@app.get("/api/project-iteration-batches/{bid}")
def get_project_iteration_batch(bid: int) -> dict:
    """读取批次进度。@param bid 批次 ID。@return 项目与调度状态。"""
    try:
        return _project_manager().batch(bid)
    except ValueError as error:
        raise HTTPException(404, str(error))


def _transition_project_batch(bid: int, action: str) -> dict:
    try:
        return _project_manager(writable=True).transition(bid, action)
    except ValueError as error:
        raise HTTPException(409, str(error))


@app.post("/api/project-iteration-batches/{bid}/start")
def start_project_iteration_batch(bid: int) -> dict:
    """启用批次自动推进。@param bid 批次 ID。@return 最新状态。"""
    return _transition_project_batch(bid, "start")


@app.post("/api/project-iteration-batches/{bid}/pause")
def pause_project_iteration_batch(bid: int) -> dict:
    """暂停后续投放并收尾当前步骤。@param bid 批次 ID。@return 最新状态。"""
    return _transition_project_batch(bid, "pause")


@app.post("/api/project-iteration-batches/{bid}/stop")
def stop_project_iteration_batch(bid: int) -> dict:
    """立即停止批次并保留全部已开始项目。@param bid 批次 ID。@return 最新状态。"""
    return _transition_project_batch(bid, "stop")


@app.get("/api/project-instances/{iid}")
def get_project_instance(iid: int) -> dict:
    """读取持久实例和路线。@param iid 实例 ID。@return 步骤及尝试详情。"""
    try:
        return _project_manager().instance(iid)
    except ValueError as error:
        raise HTTPException(404, str(error))


@app.get("/api/project-instances/{iid}/usage")
def get_project_instance_usage(iid: int) -> dict:
    """按步骤汇总已有统计，缺少证据不冒充零消耗。

    :param iid: 项目实例 ID。
    :return: 每步骤的请求、输出和数据完整性。
    """
    instance = get_project_instance(iid)
    if instance.get('content_schema') in (2, 3):
        return _project_manager().scenarios.usage(iid)
    steps = {}
    for attempt in instance["attempts"]:
        item = steps.setdefault(attempt["step_id"], {"step_id": attempt["step_id"], "tokens_in": 0,
            "tokens_out": 0, "requests": 0, "attempts": 0, "known_attempts": 0})
        item["attempts"] += 1
        try:
            usage = (_project_manager().step_usage(attempt["id"], _usage_input_tokens)
                if attempt.get("plan_id") else get_stats(attempt["run_id"]))
        except (HTTPException, OSError, ValueError):
            usage = {}
        if usage.get("usage_available"):
            item["known_attempts"] += 1
            for key in ("tokens_in", "tokens_out", "requests"):
                item[key] += usage.get(key, 0)
    for item in steps.values():
        item["complete"] = item["known_attempts"] == item["attempts"]
        if not item["known_attempts"]:
            item.update(tokens_in=None, tokens_out=None, requests=None)
    return {"instance_id": iid, "steps": list(steps.values())}


@app.get("/api/project-step-attempts/{aid}/artifacts")
def get_project_attempt_artifacts(aid: int) -> dict:
    """读取历史成果。@param aid 步骤尝试 ID。@return 验收和文件清单。"""
    try:
        return _project_manager().artifacts(aid)
    except ValueError as error:
        raise HTTPException(404, str(error))


@app.get('/api/project-instances/{iid}/scenario-tasks/{tid}/attempts')
def get_project_scenario_attempts(iid: int, tid: int) -> dict:
    """读取场景任务的实际尝试。@param iid 实例。@param tid 任务。@return 尝试与执行。"""
    try:
        return _project_manager().scenarios.attempts(iid,tid)
    except ValueError as error:
        raise HTTPException(404,str(error))


@app.get('/api/project-instances/{iid}/scenario-tasks/{tid}/artifacts')
def get_project_scenario_artifacts(iid: int, tid: int, evaluation_id: Optional[int] = None) -> dict:
    """读取固定场景回答与证据。@param iid 实例。@param tid 任务。@param evaluation_id 版本。@return 固定成果。"""
    try:
        return _project_manager().scenarios.artifacts(iid,tid,evaluation_id)
    except ValueError as error:
        raise HTTPException(404,str(error))


@app.get('/api/project-instances/{iid}/scenario-tasks/{tid}/file')
def get_project_scenario_file(iid: int, tid: int, path: str, evaluation_id: Optional[int] = None) -> dict:
    """预览清单内固定文件。@param iid 实例。@param tid 任务。@param path 路径。@param evaluation_id 版本。@return 文本。"""
    try:
        return _project_manager().scenarios.artifact_file(iid,tid,path,evaluation_id)
    except ValueError as error:
        raise HTTPException(404,str(error))


@app.get("/api/project-iterations-stream")
async def project_iterations_stream(request: Request, batch_id: int = 0, instance_id: int = 0):
    """推送页面所需状态。

    :param request: HTTP 请求。
    :param batch_id: 当前批次，零表示仅订阅批次列表。
    :param instance_id: 当前实例，非零时必须属于所选批次。
    :return: 状态事件流。
    """
    manager = _project_manager()
    if batch_id:
        get_project_iteration_batch(batch_id)
    if instance_id:
        instance = get_project_instance(instance_id)
        if not batch_id or instance["batch_id"] != batch_id:
            raise HTTPException(400, "项目实例不属于当前批次")

    async def events():
        while not await request.is_disconnected():
            payload = {"batches": manager.batches()}
            if batch_id:
                payload["batch"] = manager.batch(batch_id)
            if instance_id:
                payload["instance"] = manager.instance(instance_id)
            yield {"event": "project-state", "data": json.dumps(payload, ensure_ascii=False)}
            await asyncio.sleep(2)

    return EventSourceResponse(events())


@app.get("/api/project-step-attempts/{aid}/file")
def get_project_attempt_file(aid: int, path: str) -> dict:
    """预览固定历史文件。@param aid 尝试 ID。@param path 相对路径。@return 有界文本。"""
    try:
        return _project_manager().artifact_file(aid, path)
    except ValueError as error:
        raise HTTPException(404, str(error))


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


@app.post("/api/tasks")
def create_task(body: TaskIn):
    """
    创建单个 topic 任务定义并返回任务 ID。

    :param body: 单任务创建参数
    :return: 包含新任务 ID 的响应字典
    """
    conn = get_db()
    try:
        topic_row = conn.execute(
            "SELECT * FROM topics WHERE no=? AND deleted_at IS NULL",
            (body.topic_no,),
        ).fetchone()
        if not topic_row:
            raise HTTPException(404, f"topic {body.topic_no} not found")
        topic = dict(topic_row)
        recent_fingerprints = (
            _load_recent_topic_prompt_fingerprints(conn)
            if _should_load_topic_prompt_history(body.prompt, body.prompt_mode)
            else None
        )
    finally:
        conn.close()
    prompt = _resolve_topic_prompt(
        topic,
        body.prompt,
        body.prompt_mode,
        recent_fingerprints,
    )
    candidates = _topic_followup_candidates(topic, body.prompt, body.prompt_mode)
    with _db_lock:
        conn = get_db()
        try:
            with conn:
                account_row = _get_available_account(conn, body.account_id)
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


@app.get("/api/tasks")
def list_tasks():
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT * FROM tasks WHERE deleted_at IS NULL ORDER BY id DESC"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


@app.delete("/api/tasks/{tid}")
def delete_task(tid: int):
    """软删除旧 task 定义，历史 runs 保留。"""
    with _db_lock:
        conn = get_db()
        try:
            with conn:
                cur = conn.execute(
                    "UPDATE tasks SET deleted_at=?, status='deleted' WHERE id=? AND deleted_at IS NULL",
                    (time.time(), tid),
                )
                if cur.rowcount == 0:
                    raise HTTPException(404, "task not found")
        finally:
            conn.close()
    return {"ok": True}


@app.post("/api/task-batches")
def create_task_batch(body: BatchIn):
    """
    创建账号维度 topic 批次，并启动后台随机间隔调度。

    :param body: 批次创建参数
    :return: 包含新批次 ID 的响应字典
    """
    if not scheduler:
        raise HTTPException(500, "scheduler not ready")
    topic_ids = [int(tid) for tid in body.topic_ids if int(tid) > 0]
    if not topic_ids:
        raise HTTPException(400, "topic_ids required")
    concurrency = max(1, min(2, int(body.concurrency or 2)))
    if "concurrency" not in body.model_fields_set:
        concurrency = min(concurrency, PER_ACCOUNT_CONCURRENCY)
    elif concurrency > PER_ACCOUNT_CONCURRENCY:
        raise HTTPException(400, "并发超过账号 CLI 上限 " + str(PER_ACCOUNT_CONCURRENCY))
    interval_min = max(0, int(body.interval_min_sec or 0))
    interval_max = max(0, int(body.interval_max_sec or 0))
    if interval_max < interval_min:
        raise HTTPException(400, "interval_max_sec must be >= interval_min_sec")
    conn = get_db()
    try:
        account = _get_available_account(conn, body.account_id)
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
            _load_recent_topic_prompt_fingerprints(conn)
            if _should_load_topic_prompt_history(body.prompt, body.prompt_mode)
            else None
        )
    finally:
        conn.close()
    # 相似度计算是纯 CPU 工作，提前在写锁外完成，避免阻塞其他任务落库。
    random.shuffle(topics)
    prepared_items: list[tuple[dict, str, str]] = []
    for topic in topics:
        prompt = _resolve_topic_prompt(
            topic,
            body.prompt,
            body.prompt_mode,
            recent_fingerprints,
        )
        prepared_items.append((topic, prompt, _topic_followup_candidates(topic, body.prompt, body.prompt_mode)))
        if recent_fingerprints is not None:
            recent_fingerprints.append(_topic_prompt_fingerprint(prompt, topic))
    name = f"batch acc#{body.account_id} · {len(topic_ids)} topics"
    with _db_lock:
        conn = get_db()
        try:
            with conn:
                account_row = _get_available_account(conn, body.account_id)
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
    scheduler.submit_batch(batch_id)
    return {"id": batch_id}


@app.get("/api/task-batches")
def list_task_batches():
    """列出未删除批次及其 item 统计。"""
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT b.*, "
            "(SELECT COUNT(*) FROM task_batch_items i WHERE i.batch_id=b.id) AS item_count, "
            "(SELECT COUNT(*) FROM task_batch_items i WHERE i.batch_id=b.id AND i.status IN ('success','failed','timeout','auth_failed')) AS done_count "
            "FROM task_batches b WHERE b.deleted_at IS NULL ORDER BY b.id DESC"
        ).fetchall()
        items = [dict(r) for r in rows]
        for item in items:
            item["account_concurrency_limit"] = min(2, PER_ACCOUNT_CONCURRENCY)
            item["effective_concurrency"] = min(int(item["concurrency"] or 2), item["account_concurrency_limit"])
            account = conn.execute("SELECT * FROM accounts WHERE id=?", (item["account_id"],)).fetchone()
            item["passive_quota"] = _public_quota(dict(account)) if account else {}
            item["run_window"] = _account_run_window(dict(account)) if account else {}
            item["quota_policy"] = _public_quota_policy(dict(account)) if account else {}
        return items
    finally:
        conn.close()


@app.delete("/api/task-batches/{batch_id}")
def delete_task_batch(batch_id: int):
    """软删除批次；已产生的 run 和磁盘产物保留。"""
    with _db_lock:
        conn = get_db()
        try:
            with conn:
                cur = conn.execute(
                    "UPDATE task_batches SET deleted_at=?, status='deleted', "
                    "updated_at=julianday('now') WHERE id=? AND deleted_at IS NULL",
                    (time.time(), batch_id),
                )
                if cur.rowcount == 0:
                    raise HTTPException(404, "batch not found")
        finally:
            conn.close()
    return {"ok": True}


@app.post("/api/task-batches/{batch_id}/pause")
@app.post("/api/task-batches/{batch_id}/stop")
def pause_task_batch(batch_id: int):
    """暂停批次调度，并停止已生成的 queued/running runs 以便后续重新投放。"""
    if not runner:
        raise HTTPException(500, "runner not ready")
    with _db_lock:
        conn = get_db()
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
    conn = get_db()
    try:
        runs = conn.execute(
            "SELECT * FROM runs WHERE batch_id=? AND deleted_at IS NULL "
            "AND status IN ('queued','running','quota_wait')",
            (batch_id,),
        ).fetchall()
        run_rows = [dict(r) for r in runs]
    finally:
        conn.close()
    now = time.time()
    for run in run_rows:
        runner.persist_worker_profile(run.get("worker_container"))
        with _db_lock:
            conn = get_db()
            try:
                with conn:
                    conn.execute(
                        "UPDATE runs SET status='stopping', stop_requested_at=? WHERE id=? "
                        "AND status IN ('queued','running','quota_wait')",
                        (now, run["id"]),
                    )
            finally:
                conn.close()
        runner.cleanup(run.get("sidecar_container"), run.get("worker_container"))
        with _db_lock:
            conn = get_db()
            try:
                with conn:
                    row = conn.execute(
                        "SELECT status FROM runs WHERE id=?",
                        (run["id"],),
                    ).fetchone()
                    if row and row["status"] == "stopping":
                        conn.execute(
                            "UPDATE runs SET status='stopped', ended_at=? WHERE id=?",
                            (time.time(), run["id"]),
                        )
                    conn.execute(
                        "UPDATE task_batch_items SET status='paused', updated_at=julianday('now') "
                        "WHERE run_id=?",
                        (run["id"],),
                    )
            finally:
                conn.close()
    return {"ok": True, "paused_runs": len(run_rows)}


@app.post("/api/task-batches/{batch_id}/resume")
def resume_task_batch(batch_id: int):
    """继续已暂停的批次，把暂停项重新排队并启动后台调度。"""
    if not scheduler:
        raise HTTPException(500, "scheduler not ready")
    with _db_lock:
        conn = get_db()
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
                if not _get_available_account(conn, int(row["account_id"])):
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
    scheduler.submit_batch(batch_id)
    return {"ok": True, "resumed": True}


# ---------- captures ----------
@app.post("/api/captures/run")
def start_capture_run(body: CaptureRunIn):
    """
    选择一个账号和 topic，启动完整 HTTP 抓包分析 run。

    :param body: 抓包 run 创建参数
    :return: run id、task id、抓包模式、权限模式和运行身份快照
    """
    if not scheduler:
        raise HTTPException(500, "scheduler not ready")
    timeout_sec = max(60, int(body.timeout_sec or 1800))
    model_override = normalize_claude_model_override(body.model_override)
    permission_mode = _resolve_capture_permission_mode(body.permission_mode)
    try:
        claude_effort_level = _resolve_run_claude_effort_level(body.effort_level)
    except ValueError as e:
        raise HTTPException(400, str(e))
    conn = get_db()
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
            claude_code_version, version_source = _resolve_account_cli_version(account, body.claude_code_version)
        except ValueError as error:
            raise HTTPException(400, str(error)) from None
        topic = dict(topic_row)
        recent_fingerprints = (
            _load_recent_topic_prompt_fingerprints(conn)
            if _should_load_topic_prompt_history(body.prompt, body.prompt_mode)
            else None
        )
    finally:
        conn.close()

    prompt = _resolve_topic_prompt(
        topic,
        body.prompt,
        body.prompt_mode,
        recent_fingerprints,
    )
    run_id = uuid.uuid4().hex[:12]
    with _db_lock:
        conn = get_db()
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
                flows_path = FLOWS_DIR / account["name"] / str(task_id) / run_id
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
    scheduler.submit(run_id, account, task)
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
@app.post("/api/tasks/{tid}/run")
def run_task(tid: int):
    """
    按任务配置创建并调度一个或多个新 run。

    :param tid: tasks.id
    :return: 新建 run id 列表
    """
    conn = get_db()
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
        account_row = _get_available_account(conn, int(task["account_id"]))
        if not account_row:
            raise HTTPException(404, "account not found or disabled")
        account = dict(account_row)
    finally:
        conn.close()

    run_ids: list[str] = []
    for _ in range(int(task.get("repeat_n", 1))):
        rid = uuid.uuid4().hex[:12]
        plan = encode_followups(sample_followups(decode_followups(task.get("followup_candidates_json"))))
        timing = sample_followup_timing(decode_followups(plan), task["timeout_sec"], TIMEOUT_WRAPUP_SEC)
        claude_code_version, version_source = _resolve_account_cli_version(account)
        claude_effort_level = effective_runtime_effort()
        with _db_lock:
            conn = get_db()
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
        if not scheduler:
            raise HTTPException(500, "scheduler not ready")
        run_task_payload = dict(task)
        run_task_payload["claude_code_version"] = claude_code_version
        run_task_payload["claude_effort_level"] = claude_effort_level
        run_task_payload["followup_plan_json"] = plan
        run_task_payload["followup_timing_json"] = timing
        scheduler.submit(rid, account, run_task_payload)
        run_ids.append(rid)
    return {"run_ids": run_ids}



@app.get("/api/summary")
def runtime_summary() -> dict:
    """读取导航使用的有界聚合摘要。

    :return: 当前排队、执行、停止中及额度等待的运行总数。
    """
    conn = get_db()
    try:
        active = conn.execute(
            "SELECT COUNT(*) FROM runs WHERE deleted_at IS NULL "
            "AND status IN ('queued','running','stopping','quota_wait')"
        ).fetchone()[0]
        return {"active_runs": active}
    finally:
        conn.close()


@app.get("/api/runs")
def list_runs(limit: int = 200):
    """读取运行列表，并明确标记旧 Projects 的只读记录。

    :param limit: 最多返回的运行数量。
    :return: 运行与账号门禁的公开摘要。
    """
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT * FROM runs WHERE deleted_at IS NULL "
            "ORDER BY (started_at IS NULL), started_at DESC, created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        items = [dict(r) for r in rows]
        for item in items:
            if PROJECTS_AGENT_ENABLED and item['run_kind'] in PROJECT_RUN_KINDS:
                item['read_only'] = True
            account = conn.execute("SELECT * FROM accounts WHERE id=?", (item["account_id"],)).fetchone()
            item["passive_quota"] = _public_quota(dict(account)) if account else {}
            item["run_window"] = _account_run_window(dict(account)) if account else {}
            item["quota_policy"] = _public_quota_policy(dict(account), "warmup" if item["run_kind"] == "warmup" else "normal") if account else {}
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
        if cluster_runner and cluster_runner.for_run(run['id']) is not None:
            raw_state = cluster_runner.artifact(run['id'], 'followups.json')
            if raw_state is None:
                raise FileNotFoundError('原节点阶段文件尚未生成')
            state = json.loads(raw_state)
        else:
            path = account_runtime.run_artifact_path(run["id"], "followups.json") if account_runtime else (
                WORKSPACES_DIR / run["id"] / ".bench-followups.json")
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
    original = cluster_runner.for_run(rid) if cluster_runner else None
    if original is None:
        return None
    scope = original['record']['scope']
    node = cluster_runner.sessions.service.store.history_identity(original['node_id'])
    return {'id': original['node_id'], 'key': scope['node_key'], 'name': node['name'],
        'environment_id': scope['environment_id'], 'assignment_revision': scope['assignment_revision'],
        'generation': scope['generation']}


@app.get("/api/runs/{rid}")
def get_run(rid: str):
    """读取一条运行的原始记录与公开进度。

    :param rid: 运行 ID。
    :return: 详情及旧项目记录的只读标记。
    """
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT * FROM runs WHERE id=? AND deleted_at IS NULL",
            (rid,),
        ).fetchone()
        if not row:
            raise HTTPException(404)
        result = dict(row)
        if PROJECTS_AGENT_ENABLED and result['run_kind'] in PROJECT_RUN_KINDS:
            result['read_only'] = True
        task = conn.execute("SELECT prompt FROM tasks WHERE id=?", (result["task_id"],)).fetchone()
        result["prompt"] = task["prompt"] if task else None
        result["execution_node"] = _public_run_node(rid)
        result["followups"] = _public_followup_progress(result)
        account = conn.execute("SELECT * FROM accounts WHERE id=?", (result["account_id"],)).fetchone()
        result["passive_quota"] = _public_quota(dict(account)) if account else {}
        result["run_window"] = _account_run_window(dict(account)) if account else {}
        result["quota_policy"] = _public_quota_policy(dict(account), "warmup" if result["run_kind"] == "warmup" else "normal") if account else {}
        return result
    finally:
        conn.close()


@app.get("/api/runs/{rid}/transcript")
def get_transcript(rid: str, tail_bytes: Optional[int] = None):
    """
    返回 run workspace 中当前可读的 transcript 文本。

    :param rid: runs.id
    :param tail_bytes: 可选的尾部读取字节上限，1024～1048576；省略沿用完整文件响应
    :return: 当前运行 transcript 文本响应
    """
    _require_visible_run(rid)
    if cluster_runner:
        remote = cluster_runner.for_run(rid)
        if remote is not None:
            if tail_bytes is not None and not 1024 <= tail_bytes <= 1048576:
                raise HTTPException(400, '日志读取范围无效')
            try:
                chunk = cluster_runner.artifact_chunk(remote, 'transcript.log')
            except NodeRemoved as error:
                raise HTTPException(410, str(error)) from None
            if chunk.file_identity is None:
                raise HTTPException(404, 'transcript not yet available')
            if tail_bytes is None:
                return StreamingResponse(cluster_runner.iter_artifact(remote, 'transcript.log', first=chunk), media_type='text/plain')
            offset = max(0, chunk.size - tail_bytes)
            content = b''.join(cluster_runner.iter_artifact(remote, 'transcript.log', first=chunk, offset=offset))
            if offset and b'\n' in content:
                content = content.split(b'\n', 1)[1]
            return PlainTextResponse(content.decode(errors='replace'), headers={'X-Log-Truncated': str(offset > 0).lower()})
    p = account_runtime.run_artifact_path(rid, "transcript.log") if account_runtime else (
        WORKSPACES_DIR / rid / ".bench-transcript.log"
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


@app.get("/api/runs/{rid}/files")
def list_workspace(rid: str):
    """
    列出 run workspace 中的产物文件树。

    :param rid: runs.id
    :return: 文件/目录条目列表
    """
    _require_visible_run(rid)
    connection = get_db()
    try:
        visible_run = dict(connection.execute("SELECT run_kind FROM runs WHERE id=?", (rid,)).fetchone())
    finally:
        connection.close()
    if visible_run["run_kind"] in PROJECT_RUN_KINDS:
        if not project_iterations:
            raise HTTPException(503, "项目历史成果读取器未就绪")
        context = project_iterations.run_context(rid)
        if context and context.get('scenario_execution'):
            job = project_iterations._one('SELECT j.id FROM project_evaluation_jobs j JOIN project_execution_sources x ON x.id=j.source_id '
                'JOIN project_task_executions e ON e.id=x.execution_id WHERE e.run_id=? ORDER BY j.id DESC LIMIT 1',(rid,))
            artifact = project_iterations.scenarios.artifacts(context['id'],context['scenario_task_id'],job['id']) if job else {'files':[]}
        else:
            artifact = project_iterations.artifacts(context["attempt_id"]) if context else {"files": []}
        return [{"path": item["path"], "size": item["size"], "type": "file"} for item in artifact["files"]]
    try:
        if cluster_runner and cluster_runner.for_run(rid) is not None:
            return cluster_runner.files(rid)
        base = account_runtime.run_workspace_path(rid) if account_runtime else WORKSPACES_DIR / rid
        return list_workspace_files(base)
    except NodeRemoved as error:
        raise HTTPException(410, str(error)) from None
    except FileNotFoundError:
        raise HTTPException(404, "运行产物目录尚未提供") from None
    except (OSError, ValueError, RuntimeBusy):
        raise HTTPException(409, "运行产物目录暂时不可读取或超过读取上限") from None


@app.get("/api/runs/{rid}/file")
def preview_run_file(rid: str, path: str) -> dict:
    """预览运行产物，工程记录始终读取该轮冻结版本。

    :param rid: 已存在且可见的运行标识。
    :param path: 文件列表内的相对路径。
    :return: 有界文本及截断状态。
    """
    _require_visible_run(rid)
    connection = get_db()
    try:
        row = connection.execute("SELECT run_kind FROM runs WHERE id=?", (rid,)).fetchone()
    finally:
        connection.close()
    if row is None:
        raise HTTPException(404, "运行记录不存在")
    try:
        relative = safe_relative(path)
        if row["run_kind"] in PROJECT_RUN_KINDS:
            if not project_iterations:
                raise HTTPException(503, "项目历史成果读取器未就绪")
            context = project_iterations.run_context(rid)
            if not context:
                raise HTTPException(404, "运行的冻结产物尚未提供")
            if context.get('scenario_execution'):
                job = project_iterations._one('SELECT j.id FROM project_evaluation_jobs j JOIN project_execution_sources x ON x.id=j.source_id '
                    'JOIN project_task_executions e ON e.id=x.execution_id WHERE e.run_id=? ORDER BY j.id DESC LIMIT 1', (rid,))
                if not job:
                    raise HTTPException(404, "运行的冻结产物尚未提供")
                return project_iterations.scenarios.artifact_file(context['id'], context['scenario_task_id'], relative, job['id'])
            return project_iterations.artifact_file(context['attempt_id'], relative)
        if cluster_runner and cluster_runner.for_run(rid) is not None:
            try:
                return cluster_runner.file(rid, relative)
            except NodeRemoved as error:
                raise HTTPException(410, str(error)) from None
            except FileNotFoundError:
                raise HTTPException(404, "原节点产物文件已移除或尚未提供") from None
            except (OSError, ValueError, RuntimeBusy):
                raise HTTPException(503, "原节点产物文件读取失败，请稍后查询") from None
        workspace = account_runtime.run_workspace_path(rid) if account_runtime else WORKSPACES_DIR / rid
        return read_workspace_file(workspace.parent, workspace.name, relative)
    except ValueError as error:
        raise HTTPException(400, str(error)) from None
    except OSError:
        raise HTTPException(404, "产物文件已移除或暂时不可读取") from None


@app.get("/api/runs/{rid}/stats")
def get_stats(rid: str):
    """
    聚合 run 的 token、请求数和采集可用性。

    :param rid: runs.id
    :return: token / request 聚合结果及 available / usage_available 状态
    """
    _require_visible_run(rid)
    if cluster_runner and cluster_runner.for_run(rid) is not None:
        try:
            return cluster_runner.stats(rid)
        except NodeRemoved as error:
            raise HTTPException(410, str(error)) from None
        except (OSError, ValueError, RuntimeBusy):
            raise HTTPException(503, "原节点用量统计读取失败，请稍后查询") from None
    base = FLOWS_DIR
    # flows 目录按 account/task/run 分层，扫描所有匹配
    matches = list(base.rglob(f"{rid}/stats.jsonl"))
    # 兼容入口是固定链接；按 run 目录列出分代文件，排除续聊/API，避免扫描账号 HOME。
    for directory in base.glob(f"*/*/{rid}"):
        if (directory / "stats.jsonl").is_file():
            matches.append(directory / "stats.jsonl")
        matches.extend(sorted((directory / "executions").glob("*/stats.jsonl")))
    matches = list({path.resolve(): path for path in matches}.values())
    return run_usage([path.resolve() for path in matches], lambda: _aggregate_claude_session_usage(rid))


@app.get("/api/runs/{rid}/capture")
def get_capture(rid: str, path: Optional[str] = None):
    """
    返回抓包 run 的索引、文件列表或白名单文件预览。

    :param rid: runs.id
    :param path: 可选的公开清单相对路径。
    :return: 脱敏后的抓包索引与文件元信息
    """
    _require_visible_run(rid)
    conn = get_db()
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
    if cluster_runner and (execution := cluster_runner.for_run(rid)) is not None:
        try:
            summary = cluster_runner.capture(rid, running=run.get('status') in ('running', 'stopping'), relative=path)
        except NodeRemoved as error:
            raise HTTPException(410, str(error)) from None
        except (OSError, ValueError, RuntimeBusy):
            raise HTTPException(503, "原节点抓包读取失败，请核对公开路径或稍后查询") from None
        if path is not None:
            return summary
        location = f"node:{execution['node_key']}/run:{rid}"
        return {**summary, 'run_id': rid, 'mode': run.get('capture_mode') or 'full_http',
            'model_override': run.get('capture_model_override'),
            'permission_mode': _resolve_capture_permission_mode(run.get('capture_permission_mode')),
            'claude_code_version': run.get('claude_code_version'),
            'claude_code_version_source': run.get('claude_code_version_source'),
            'claude_effort_level': run.get('claude_effort_level'), 'flows_dir': location,
            'index_path': location + '/capture_index.json'}

    try:
        capture_dirs = _resolve_capture_flows_dirs(run)
    except ValueError:
        capture_dirs = None
    flows_dir = capture_dirs[0] if capture_dirs else FLOWS_DIR / "_missing" / rid
    if path is not None:
        if not 1 <= len(path) <= 512:
            raise HTTPException(400, "抓包文件路径无效")
        try:
            return capture_file_preview(flows_dir, path)
        except (ValueError, OSError):
            raise HTTPException(404, "文件不存在或不支持公开预览") from None
    index_path = Path(run["capture_summary_path"]) if run.get("capture_summary_path") else flows_dir / "capture_index.json"
    summary = capture_summary(flows_dir, running=run.get("status") in ("running", "stopping"))
    return {
        **summary,
        "run_id": rid,
        "mode": run.get("capture_mode") or "full_http",
        "model_override": run.get("capture_model_override"),
        "permission_mode": _resolve_capture_permission_mode(
            run.get("capture_permission_mode")
        ),
        "claude_code_version": run.get("claude_code_version"),
        "claude_code_version_source": run.get("claude_code_version_source"),
        "claude_effort_level": run.get("claude_effort_level"),
        "flows_dir": str(flows_dir),
        "index_path": str(index_path),
    }


@app.post("/api/runs/{rid}/stop")
def stop_run(rid: str) -> dict:
    """停止用户指定的运行。@param rid 运行标识。@return 成功标记；初始终态仍拒绝。"""
    return _request_run_stop(rid, allow_terminal=False)


def _stop_project_run(rid: str, *, recover_stopping: bool = False) -> dict:
    """按项目收口意图幂等停止。@param rid 运行标识。@param recover_stopping 是否接续原停止。@return 实际停止或原终态标记。"""
    return _request_run_stop(rid, allow_terminal=True, recover_stopping=recover_stopping)


def _request_run_stop(rid: str, *, allow_terminal: bool, recover_stopping: bool = False) -> dict:
    """串行停止同一运行，防止恢复与原清理同时处理执行。

    :param rid: 原运行。
    :param allow_terminal: 是否接受已完成运行。
    :param recover_stopping: 整体停用是否接续原停止意图。
    :return: 原执行收口结果。
    """
    with _run_stop_locks_lock:
        # 原清理回调可以重复停止同一运行；同线程重入后由 stopping 状态幂等收口。
        lock = _run_stop_locks.setdefault(rid, threading.RLock())
    with lock:
        return _request_run_stop_locked(rid, allow_terminal=allow_terminal, recover_stopping=recover_stopping)


def _reconcile_stopping_run(run: dict) -> None:
    """在整体停用中核对本机隔离现场，原维护协议继续保护 API 收尾。

    :param run: 已冻结原代次与执行 token 的运行。
    :return: None，未知停止结果继续抛错保留原意图。
    """
    token = run.get('worker_container') or run.get('sidecar_container')
    if not account_runtime or not token or cluster_runner and cluster_runner.handles(token):
        return
    # 与环境重建共用生命周期锁，使代次核验和维护收口属于同一个现场。
    with account_runtime.environment_lock(run.get('environment_id')):
        connection = get_db()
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
            account_runtime.maintenance(row['environment_id'], 'reconcile')
        elif row['state'] not in ('ready', 'stopped'):
            raise RuntimeBusy('原运行环境仍待核对，请继续整体停用')


def _request_run_stop_locked(rid: str, *, allow_terminal: bool, recover_stopping: bool) -> dict:
    """按当前执行代次认领停止，长IO留在数据库锁外。

    :param rid: 运行标识。
    :param allow_terminal: 内部收口是否接受已确定终态或已认领停止。
    :param recover_stopping: 是否持有同运行停止锁接续原停止意图。
    :return: 成功标记；归属、状态或执行代次不符时拒绝。
    """
    if not runner:
        raise HTTPException(500, "运行器尚未就绪")
    warmup_binding_id: Optional[int] = None
    conn = get_db()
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
    if allow_terminal and (run["status"] in _TERMINAL_RUN_STATUSES or run['status'] == 'stopping' and not recovering):
        return {"ok": True}
    if PROJECTS_AGENT_ENABLED and run['run_kind'] in PROJECT_RUN_KINDS:
        raise HTTPException(409, '旧 Projects 执行记录为只读历史')
    if run["status"] not in ("queued", "running", "quota_wait") and not recovering:
        raise HTTPException(400, f"运行 {rid} 当前不是 queued/running 状态")
    runner.persist_worker_profile(run.get("worker_container"))
    with _db_lock:
        conn = get_db()
        try:
            with conn:
                current = conn.execute("SELECT * FROM runs WHERE id=? AND deleted_at IS NULL", (rid,)).fetchone()
                if not current:
                    raise HTTPException(404, "运行记录不存在")
                if current["status"] in _TERMINAL_RUN_STATUSES or current['status'] == 'stopping' and not recovering:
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
                    (time.time(), rid, run["quota_attempt"], int(recovering)),
                )
                if claimed.rowcount != 1:
                    # 数据库状态条件同时保护其他连接刚写入的终态，未认领者不执行清理。
                    latest = conn.execute("SELECT status FROM runs WHERE id=? AND deleted_at IS NULL", (rid,)).fetchone()
                    if not latest:
                        raise HTTPException(404, "运行记录不存在")
                    if latest["status"] in _TERMINAL_RUN_STATUSES | {"stopping"}:
                        return {"ok": True}
                    raise HTTPException(409, "运行状态或执行代次已变化，请重试停止")
        finally:
            conn.close()
    runner.cleanup(run.get("sidecar_container"), run.get("worker_container"))
    if recovering:
        _reconcile_stopping_run(run)
    with _db_lock:
        conn = get_db()
        try:
            with conn:
                row = conn.execute("SELECT status FROM runs WHERE id=?", (rid,)).fetchone()
                if row and row["status"] == "stopping":
                    conn.execute(
                        "UPDATE runs SET status='stopped', ended_at=? WHERE id=? AND quota_attempt=? AND status='stopping'",
                        (time.time(), rid, run["quota_attempt"]),
                    )
        finally:
            conn.close()
    if warmup_scheduler:
        warmup_scheduler.handle_run_terminal(rid, warmup_binding_id)
    return {"ok": True}


@app.delete("/api/runs/{rid}")
def delete_run(rid: str):
    """
    软删除终态 run；workspace、flow 和 transcript 保留。

    :param rid: runs.id
    :return: 删除成功标记
    """
    with _db_lock:
        conn = get_db()
        try:
            with conn:
                row = conn.execute(
                    "SELECT status,run_kind FROM runs WHERE id=? AND deleted_at IS NULL",
                    (rid,),
                ).fetchone()
                if not row:
                    raise HTTPException(404, "运行记录不存在")
                if PROJECTS_AGENT_ENABLED and row['run_kind'] in PROJECT_RUN_KINDS:
                    raise HTTPException(409, '旧 Projects 执行记录为只读历史')
                if row["status"] in ("queued", "running", "stopping", "quota_wait"):
                    raise HTTPException(409, f"运行 {rid} 仍处于 {row['status']} 状态，请先停止并收口")
                cur = conn.execute(
                    "UPDATE runs SET deleted_at=? WHERE id=? AND deleted_at IS NULL",
                    (time.time(), rid),
                )
                if cur.rowcount == 0:
                    raise HTTPException(404, "运行记录不存在")
        finally:
            conn.close()
    return {"ok": True}


@app.post("/api/runs/{rid}/continue/start")
def continue_run_start(rid: str):
    """
    启动 run 继续对话会话，前端随后连接返回的 WebSocket。

    :param rid: runs.id
    :return: 继续会话 ID、Claude session ID 和 WebSocket 路径
    """
    if not continue_manager:
        raise HTTPException(500, "继续对话管理器尚未就绪")
    conn = get_db()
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
        if run["status"] not in _TERMINAL_RUN_STATUSES:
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
        _ensure_run_claude_code_version(run)
        _ensure_run_claude_effort_level(run)
    except ValueError as e:
        raise HTTPException(400, str(e))
    with _oauth_owner_lock(str(account["name"])):
        conn = get_db()
        try:
            current_account_row = _get_available_account(conn, int(account["id"]))
            if not current_account_row:
                raise HTTPException(404, "账号不存在或已停用")
            account = dict(current_account_row)
        finally:
            conn.close()
        policy = _account_run_window(account)
        if not policy["allowed"]:
            raise HTTPException(409, _window_message(policy))
        remote_continue = False
        try:
            remote_continue = bool(cluster_continues and cluster_continues.routes(account))
            session = continue_manager.start(run, account)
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
        "quota": _public_quota(account),
    }


@app.websocket("/api/run-continue/ws/{sid}")
async def continue_run_ws(websocket: WebSocket, sid: str):
    """
    按原 run 权限模式恢复 Claude 会话，并通过 PTY 双向连接浏览器 xterm。

    :param websocket: 浏览器 WebSocket 连接
    :param sid: continue 会话 ID
    :return: None
    """
    if V3_ENABLED and not _v3_websocket_authorized(websocket):
        await websocket.close(code=4401)
        return
    await websocket.accept()
    if not continue_manager:
        await websocket.close(code=4500)
        return
    session = continue_manager.get(sid)
    if not session:
        await websocket.send_text(json.dumps(
            {"type": "error", "msg": "session not found"}))
        await websocket.close(code=4004)
        return

    api = continue_manager.runner.client.api
    loop = asyncio.get_running_loop()
    closed = asyncio.Event()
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
            if session.status != "running" or continue_manager.get(sid) is not session:
                return
            if cluster_continues and cluster_continues.handles(session.worker_id):
                raw = cluster_continues.open(session.worker_id)
                bridge.update(raw=raw, exec_id=session.worker_id, generation=session.generation)
                return
            if account_runtime:
                exec_id, raw = open_continue_pty(account_runtime, session.worker_id, session.session_id,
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
            exec_id = api.exec_create(session.worker_id, command, stdin=True, tty=True, user=WORKER_USER,
                environment=_claude_exec_env(True, environment), workdir='/workspace')["Id"]
            sock = api.exec_start(exec_id, detach=False, tty=True, stream=False, socket=True, demux=False)
            raw = getattr(sock, "_sock", None) or sock
            raw.setblocking(False)
            bridge.update(raw=raw, exec_id=exec_id, generation=session.generation)

    async def recover_managed_oauth_once(generation: int) -> None:
        """仅向原代次交互执行回写 cc2api 凭据，等待和关闭时禁止重试。"""
        conn = get_db()
        try:
            row = _get_available_account(conn, session.account_id)
            account = dict(row) if row else None
        finally:
            conn.close()
        if not account or account.get("cc2api_account_id") is None:
            return
        try:
            if session.status != "running" or session.generation != generation:
                return
            if quota_guard and quota_guard.snapshot(account)["blocked"]:
                return
            await asyncio.to_thread(_sync_bound_account_credentials, account, 600, True)
            def sync_worker() -> None:
                """锁内同步原代次凭据，返回 None。"""
                with session.guard_lock:
                    if session.status == "running" and session.generation == generation:
                        continue_manager.runner.sync_managed_credentials_to_worker(session.worker_id)
            if session.status != "running" or session.generation != generation:
                return
            await asyncio.to_thread(sync_worker)
            if bridge["raw"] is not None:
                await asyncio.to_thread(continue_manager.send_input, session, generation, bridge["raw"], b"\x03")
                await asyncio.sleep(1)
                await asyncio.to_thread(continue_manager.send_input, session, generation, bridge["raw"],
                    "检测到认证失败，cc2api 已刷新凭据。请重试刚才失败的请求；若仍失败请停止。\r".encode())
        except Exception as exc:
            if websocket.client_state == WebSocketState.CONNECTED:
                await websocket.send_text(json.dumps({"type": "error", "msg": _redact_cc2api_error(exc)}))

    async def pump_container_to_ws() -> None:
        """跟随会话代次替换 PTY，等待时保持 WS。返回 None。"""
        nonlocal auth_tail, auth_refresh_task
        last_state = None
        try:
            while not closed.is_set():
                if continue_manager.get(sid) is not session or session.status == "closed":
                    if session.quota.get("message"):
                        await websocket.send_text(json.dumps({"type": "error", "msg": session.quota["message"]}))
                    break
                if session.status == "running" and bridge["generation"] != session.generation:
                    await asyncio.to_thread(close_bridge)
                    auth_tail = ""
                    if auth_refresh_task and not auth_refresh_task.done():
                        auth_refresh_task.cancel()
                    auth_refresh_task = None
                    await asyncio.to_thread(open_bridge)
                event = {"type": "quota_state", "status": session.status,
                         "message": session.quota.get("message", ""),
                         "resume_at": session.quota.get("resume_at"), "generation": session.generation,
                         "run_window": session.run_window}
                signature = json.dumps(event)
                if signature != last_state:
                    await websocket.send_text(signature)
                    last_state = signature
                if session.status == "quota_wait":
                    await asyncio.to_thread(close_bridge)
                    await asyncio.sleep(0.2)
                    continue
                raw = bridge["raw"]
                if raw is None:
                    await asyncio.sleep(0.2)
                    continue
                try:
                    data = await asyncio.wait_for(loop.sock_recv(raw, 4096), timeout=1)
                except asyncio.TimeoutError:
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
                    auth_refresh_task = asyncio.create_task(recover_managed_oauth_once(session.generation))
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
                                if cluster_continues and cluster_continues.handles(bridge["exec_id"]):
                                    await asyncio.to_thread(bridge["raw"].resize, int(event.get("rows") or 36), int(event.get("cols") or 120))
                                else:
                                    api.exec_resize(bridge["exec_id"], height=int(event.get("rows") or 36), width=int(event.get("cols") or 120))
                            except Exception:
                                pass
                        continue
                    if event.get("type") == "input":
                        data = str(event.get("data") or "").encode()
                if data and bridge["raw"] is not None:
                    sent = await asyncio.to_thread(continue_manager.send_input, session, bridge["generation"], bridge["raw"], data)
                    if not sent and session.run_window and not session.run_window["allowed"]:
                        await websocket.send_text(json.dumps({"type": "run_window", "run_window": session.run_window,
                            "message": _window_message(session.run_window)}))
        except WebSocketDisconnect:
            pass
        except Exception:
            if websocket.client_state == WebSocketState.CONNECTED:
                await websocket.send_text(json.dumps({"type": "error", "msg": "续聊输入处理失败，请核对原会话与节点状态"}))
        finally:
            closed.set()

    output = asyncio.create_task(pump_container_to_ws())
    incoming = asyncio.create_task(pump_ws_to_container())
    try:
        await asyncio.wait((output, incoming), return_when=asyncio.FIRST_COMPLETED)
    finally:
        session.connected = False
        closed.set()
        for task in (output, incoming, auth_refresh_task):
            if task and not task.done():
                task.cancel()
        await asyncio.gather(output, incoming, return_exceptions=True)
        await asyncio.to_thread(close_bridge)
        await asyncio.to_thread(continue_manager.cleanup, sid)
        if websocket.client_state == WebSocketState.CONNECTED:
            await websocket.close()


@app.delete("/api/run-continue/{sid}")
def continue_run_cancel(sid: str):
    """关闭继续对话 session，并回写可能刷新的凭据。"""
    if continue_manager:
        continue_manager.cleanup(sid)
    return {"ok": True}


def _require_visible_run(rid: str) -> None:
    """
    确保 run 未被软删。

    :param rid: runs.id
    :return: None
    """
    conn = get_db()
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
@app.get("/api/runs-stream")
async def stream_runs():
    async def gen():
        last_payload = ""
        while True:
            rows = await asyncio.to_thread(list_runs, 100)
            payload = json.dumps(rows, default=str, ensure_ascii=False)
            if payload != last_payload:
                last_payload = payload
                yield {"event": "runs", "data": payload}
            await asyncio.sleep(1)
    return EventSourceResponse(gen())


def _v3_websocket_authorized(websocket: WebSocket) -> bool:
    """同时验证服务来源、浏览器会话及短期路径票据。"""
    secret = os.environ.get("V3_INTERNAL_TOKEN", "")
    actual = websocket.headers.get("authorization", "").removeprefix("Bearer ")
    if len(secret) < 32 or not secrets.compare_digest(secret, actual):
        return False
    cookie = websocket.cookies.get(_SESSION_COOKIE, "")
    if not _verify_session_token(cookie):
        return False
    try:
        ticket = websocket.query_params.get("ticket", "")
        raw = base64.urlsafe_b64decode(ticket + "=" * (-len(ticket) % 4)).decode()
        path, expires, digest, signature = raw.split("|")
        expected = hmac.new(_SESSION_SECRET.encode(), f"{path}|{expires}|{digest}".encode(), hashlib.sha256).hexdigest()
        return (int(expires) >= time.time() and int(expires) <= time.time() + 120
            and path == websocket.url.path
            and digest == hashlib.sha256(cookie.encode()).hexdigest()
            and secrets.compare_digest(signature, expected))
    except (ValueError, UnicodeError):
        return False


_agy_auth_manager = None
_agy_auth_manager_lock = threading.Lock()


def _resume_account_deletions() -> None:
    """重新进入原账号的删除流程，已归档和已经换代的环境保持独立。@return 无。"""
    connection = get_db()
    try:
        pending = connection.execute("SELECT json_extract(e.fingerprint_json,'$.account_deletion') FROM "
            "account_environments e JOIN accounts a ON a.id=e.account_id WHERE a.deleted_at IS NULL "
            "AND json_type(e.fingerprint_json,'$.account_deletion')='object'").fetchall()
    finally:
        connection.close()
    for item in pending:
        scope = json.loads(item[0])
        try:
            _delete_account(scope['account_id'], scope)
        except (HTTPException, RuntimeError, OSError, ValueError, DockerException):
            continue


def _agy_account_hostname(target_account_id: int) -> str | None:
    """读取 AGY 账号环境持久主机名。@param target_account_id 网关账号 ID。@return 主机名或 None。"""
    from agy_environment import lookup as lookup_agy_environment
    if not account_runtime:
        return None
    row = lookup_agy_environment(account_runtime, target_account_id)
    if not row:
        return None
    fingerprint = json.loads(row.get('fingerprint_json') or '{}')
    return fingerprint.get('hostname') if isinstance(fingerprint, dict) else None


def _agy_account_source_version(target_account_id: int) -> str:
    """读取 AGY 账号当前生效内核对应的原生 CLI 版本，本地直读盘面、远端优先读中央缓存并按需补查。
    首次建号或尚未登记/选核的环境默认 1.5.20；已登记环境的归属查询、远端探测或本地配置异常时 fail-closed 报错，
    避免把 1.6.1 账号静默降级为 1.5.20 进而误触发网关模型目录回滚。
    @param target_account_id 网关账号 ID。
    @return 现役原生 CLI 版本号。
    """
    from agy_auth import ACTIVE_TUI_SOURCES, CANDIDATE_VERSION
    from agy_environment import lookup as lookup_agy_environment
    from agy_kernel import effective_kernel
    from agy_kernel_selection import observed_source_version

    if not account_runtime:
        return CANDIDATE_VERSION
    row = lookup_agy_environment(account_runtime, target_account_id)
    if not row:
        return CANDIDATE_VERSION
    if agy_placement is not None:
        try:
            assignment = agy_placement.store.agy_assignment(target_account_id)
        except Exception as error:
            raise ValueError('AGY 账号内核版本待核对') from error
        if not isinstance(assignment, dict) or assignment.get('kind') not in ('local', 'ssh'):
            raise ValueError('AGY 账号内核版本待核对')
        if assignment['kind'] == 'ssh':
            cached = observed_source_version(account_runtime, row)
            if cached in ACTIVE_TUI_SOURCES:
                return cached
            if assignment.get('phase') != 'ready':
                raise ValueError('AGY 账号内核版本待核对')
            try:
                handled, catalog = agy_placement.control(row, 'kernel-read', {})
            except Exception as error:
                raise ValueError('AGY 账号内核版本待核对') from error
            current = catalog.get('current') if handled and isinstance(catalog, dict) else None
            if not isinstance(current, dict):
                raise ValueError('AGY 账号内核版本待核对')
            version = current.get('source_version')
            if version in ACTIVE_TUI_SOURCES:
                return version
            if current.get('kernel') is None:
                return CANDIDATE_VERSION
            raise ValueError('AGY 账号内核版本待核对')
    current = effective_kernel(account_runtime, row)
    if not isinstance(current, dict):
        raise ValueError('AGY 账号内核版本待核对')
    version = current.get('source_version')
    if version in ACTIVE_TUI_SOURCES:
        return version
    if current.get('kernel') is None:
        return CANDIDATE_VERSION
    raise ValueError('AGY 账号内核版本待核对')


def _get_agy_auth_manager(*, require_existing_dir: bool = False):
    """按统一配置懒加载 AgyAuthManager，确保清理循环与管理路由共用一致的主机名与内核版本解析回调。
    @param require_existing_dir 为 True 时仅当 agy-auth 目录已存在才初始化。
    @return AgyAuthManager 实例或 None。
    """
    global _agy_auth_manager
    from agy_auth import AgyAuthManager
    with _agy_auth_manager_lock:
        if (_agy_auth_manager is None and account_runtime
                and (not require_existing_dir or (BENCH_DATA / 'agy-auth').exists())):
            _agy_auth_manager = AgyAuthManager(
                account_runtime.client,
                BENCH_DATA,
                HOST_BENCH_DATA,
                account_runtime.image,
                account_runtime.network,
                hostname_lookup=_agy_account_hostname,
                source_version_lookup=_agy_account_source_version,
            )
        return _agy_auth_manager


async def _agy_auth_cleanup_loop():
    """回收到期原生授权并收口容量操作，失败保留原操作等待重试。@return 无。"""
    while True:
        try:
            def cleanup():
                """在现有部署门禁内读取同操作资源。"""
                with UPDATE_GATE.admission('agy-auth:cleanup'):
                    manager = _get_agy_auth_manager(require_existing_dir=True)
                    try:
                        if manager:
                            manager.cleanup()
                    finally:
                        if account_runtime:
                            from agy_capacity import reconcile_pending
                            _resume_account_deletions()
                            reconcile_pending(account_runtime)
                            if agy_placement:
                                agy_placement.reconcile_capacities()
                                agy_placement.reconcile_retired()
            await asyncio.to_thread(cleanup)
        except Exception:
            # 失败保留私有材料，下一周期按原归属重试。
            pass
        await asyncio.sleep(30)


_AGY_AUTH_ROUTE_SAFE_ERRORS = frozenset({
    "输入超限",
    "平台正在维护，等待本次更新完成",
})


def _log_agy_auth_warning(action: str, account_id: int | None, error_type: str, reason: str | None = None) -> None:
    """记录脱敏后的 AGY 原生管理操作告警日志，严禁输出凭据、授权码或代理信息。

    @param action 路由动作名。
    @param account_id 请求中的正整数账号 ID；未提供或非法时为 None。
    @param error_type 异常类名或固定错误分类。
    @param reason 仅限白名单内的安全错误摘要；未命中时省略。
    @return 无。
    """
    safe_action = action if action in AGY_AUTH_ACTIONS else "invalid"
    # 未命中白名单时仅输出异常类名，防止下游异常正文透出 token、授权码或代理账密。
    if reason:
        logging.getLogger(__name__).warning(
            "AGY 原生操作失败 action=%s account_id=%s error_type=%s reason=%s",
            safe_action, account_id, error_type, reason)
    else:
        logging.getLogger(__name__).warning(
            "AGY 原生操作失败 action=%s account_id=%s error_type=%s",
            safe_action, account_id, error_type)


@app.post("/internal/v3/agy-auth/{action}")
async def v3_agy_auth(action: str, request: Request):
    """在受信管理通道执行 AGY 原生账号操作。@param action 操作。@param request 私有输入。@return 有界原生结果。"""
    from agy_auth import EXCHANGE_CLIENT_ERRORS, AgyEligibilityError

    if not V3_ENABLED or not account_runtime:
        _log_agy_auth_warning(action, None, "HTTPException", "AGY 管理能力尚未就绪")
        raise HTTPException(503, "AGY 管理能力尚未就绪")
    account_id: int | None = None
    try:
        payload = await request.body()
        if len(payload) > 65536:
            raise ValueError("输入超限")
        value = json.loads(payload)
        if isinstance(value, dict):
            raw_account_id = value.get("account_id")
            # 仅提取合法正整数账号 ID，避免恶意或异常类型载荷进入日志。
            if type(raw_account_id) is int and raw_account_id >= 1:
                account_id = raw_account_id
        def execute():
            """复用部署门禁，私有参数只在本操作内传递。"""
            with UPDATE_GATE.admission('agy-auth:' + action):
                return _get_agy_auth_manager().handle(action, value)
        return await asyncio.to_thread(execute)
    except AgyEligibilityError as error:
        # 资格验证失败时日志仅输出固定安全摘要，verify 路由额外透传白名单验证链接供网关持久化展示。
        _log_agy_auth_warning(
            action,
            account_id,
            type(error).__name__,
            safe_agy_auth_error_summary(error, extra_messages=_AGY_AUTH_ROUTE_SAFE_ERRORS),
        )
        if action == "verify":
            return JSONResponse(
                status_code=502,
                content={
                    "detail": str(error),
                    "error_code": "eligibility_check_failed",
                    "validation_url": error.validation_url,
                },
            )
        raise HTTPException(503, "AGY 原生操作未完成，请核对原会话或凭据操作") from None
    except Exception as error:
        # 解析及下游错误正文可能含授权码或代理账密，日志仅保留白名单摘要或异常类名，公开响应只给固定状态。
        summary = safe_agy_auth_error_summary(error, extra_messages=_AGY_AUTH_ROUTE_SAFE_ERRORS)
        _log_agy_auth_warning(
            action,
            account_id,
            type(error).__name__,
            summary,
        )
        if action == "exchange" and summary in EXCHANGE_CLIENT_ERRORS:
            raise HTTPException(400, summary) from None
        if action == "verify" and summary in ("AGY 平台额度读取失败", "AGY 访问凭据有效期不足"):
            raise HTTPException(503, summary) from None
        raise HTTPException(503, "AGY 原生操作未完成，请核对原会话或凭据操作") from None


@app.post("/internal/v3/session")
def v3_session_grant():
    """受控管理桥交换独立 HttpOnly 会话，不返回管理密码。"""
    if not V3_ENABLED:
        raise HTTPException(404)
    response = JSONResponse({"ok": True})
    response.set_cookie(_SESSION_COOKIE, _make_session_token(WEBUI_USER), httponly=True,
        samesite="strict", path="/runtime", max_age=_SESSION_TTL)
    return response


@app.get("/internal/v3/session/verify")
def v3_session_verify(request: Request):
    """验证浏览器会话；仅内部桥可调用。"""
    if not V3_ENABLED or not _verify_session_token(request.cookies.get(_SESSION_COOKIE, "")):
        raise HTTPException(401)
    return {"ok": True}


@app.post("/api/terminal-ticket")
def v3_terminal_ticket(request: Request, body: dict):
    """签发一分钟且绑定会话及具体 WS 路径的票据。"""
    cookie = request.cookies.get(_SESSION_COOKIE, "")
    if not V3_ENABLED or not _verify_session_token(cookie):
        raise HTTPException(401)
    path = body.get("path", "")
    if not re.fullmatch(r"/api/(?:accounts/login/ws|run-continue/ws)/[a-f0-9]{12}", path):
        raise HTTPException(400, "终端路径不合法")
    payload = f"{path}|{int(time.time()) + 60}|{hashlib.sha256(cookie.encode()).hexdigest()}"
    signature = hmac.new(_SESSION_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return {"ticket": base64.urlsafe_b64encode(f"{payload}|{signature}".encode()).decode().rstrip("=")}


@app.get("/internal/v3/proxy-references")
def v3_proxy_references():
    """提供内部目录引用，沿用服务鉴权且禁止公开代理认证。

    :return: 任务账号、草稿及 SSH 节点的内部摘要引用
    """
    if not V3_ENABLED:
        raise HTTPException(404)
    # 读取期间完成的切线也使旧引用快照失效，不能仅检查读取结束时是否忙碌。
    result = task_proxy_activity.references(lambda: collect_references(
        get_db, _login_drafts() if account_runtime else None, cluster_service))
    if not account_runtime or cluster_service is None:
        result["complete"] = False
    return result


@app.get("/internal/v3/node-proxies")
def v3_node_proxies():
    """提供内部 SSH 节点代理只读投影，供网关桥匹配代理目录并输出脱敏展示字段。

    :return: SSH 节点代理列表及完整性标志
    """
    if not V3_ENABLED:
        raise HTTPException(404)
    if cluster_service is None:
        return {"items": [], "complete": False}
    def read():
        items, complete = cluster_service.list_node_proxies()
        return {"items": items, "complete": complete}
    return task_proxy_activity.references(read)


@app.post("/internal/v3/proxy-sync")
def v3_proxy_sync(body: dict):
    """使用内部服务证明同步空闲任务、草稿或 SSH 节点代理，保持原维护门禁。

    :param body: 私有同步目标与连接
    :return: 可重试的同步状态，禁止公开私有配置
    """
    if not V3_ENABLED or not account_runtime or not login_manager:
        raise HTTPException(503, "线路同步运行时尚未就绪")
    try:
        with UPDATE_GATE.admission('proxy-linked-sync'):
            return synchronize_proxy(body, get_db, _db_lock, account_runtime, _login_drafts(),
                _oauth_owner_lock, _profile_lock, login_manager.has_active_name, cluster_service=cluster_service)
    except (ValueError, KeyError, TypeError, OSError, RuntimeError, DockerException):
        raise HTTPException(409, "关联环境正在使用或等待对账，稍后重试同步") from None


@app.post("/internal/v3/quiesce/{account_id}")
def v3_quiesce(account_id: int, body: dict):
    """凭配置事务的门禁证明收口固定实例，避免配置修改后仍发送旧请求。

    :param account_id: cc2api 账号 ID
    :param body: 当前 owner 与 generation
    :return: 已确认空闲并停止的结果
    """
    if not account_runtime:
        raise HTTPException(404)
    from agy_environment import lookup as agy_lookup, quiesce as agy_quiesce
    agy=agy_lookup(account_runtime,account_id)
    if agy:
        try:
            with account_runtime.environment_lock(agy['environment_id']):
                handled, _ = agy_placement.control(agy, 'quiesce', body) if agy_placement else (False, None)
                if not handled:
                    agy_quiesce(account_runtime,agy,body)
        except (ValueError,RuntimeError,OSError):
            raise HTTPException(409,'AGY环境仍有原生工作或配置许可已变化') from None
        return {'ok':True}
    connection = get_db()
    try:
        account = connection.execute("SELECT * FROM accounts WHERE cc2api_account_id=? AND deleted_at IS NULL", (account_id,)).fetchone()
    finally:
        connection.close()
    if not account:
        return {"ok": True}
    account = dict(account)
    with account_runtime._account_lock(account):
        snapshot = cc2api_client._request("GET", f"/admin/runtime/accounts/{account_id}/lease")
        lease = snapshot.get("lease")
        if not lease or not lease.get("exclusive", True) or lease["owner"] != body.get("owner") or lease["generation"] != body.get("generation") or snapshot["active"]:
            raise HTTPException(409, "配置门禁证明无效")
        if cluster_service and cluster_service.store.assignment(account['id'])['kind']=='ssh':
            if login_manager and login_manager.has_active_name(account['name']):
                raise HTTPException(409,'原节点登录已预留账号，配置事务继续等待')
            try:
                quiesce_remote(cluster_service,account_runtime,account,lease)
            except (ValueError,RuntimeError,KeyError):
                raise HTTPException(409,'所属节点仍有工作或配置收口需要核对') from None
            except Exception:
                raise HTTPException(503,'所属节点实际停止暂未确认，请稍后核对') from None
            return {"ok": True}
        row = account_runtime._row(account["name"], account["id"])
        with account_runtime.lock:
            busy = bool(account_runtime.environment_jobs(row["environment_id"]))
        if busy or account_runtime._running_sender_active(row):
            raise HTTPException(409, "账号环境仍有工作或发送连接")
        if row["container_id"]:
            try:
                account_runtime._stop_environment(row)
            except NotFound:
                pass
        account_runtime._update(row, state="stopped")
    return {"ok": True}


class AgyCapacityIn(BaseModel):
    """受信网关冻结的 AGY 容量操作。"""

    model_config = ConfigDict(extra='forbid')
    operation_id: StrictStr
    before: StrictInt
    target: StrictInt
    phase: Literal['prepare', 'settle', 'reconcile']


@app.post('/internal/v3/agy-capacity/{account_id}')
def v3_agy_capacity(account_id: int, body: AgyCapacityIn) -> dict:
    """在所属环境应用或收口容量变更。@param account_id 网关账号。@param body 原操作。@return 同操作回执。"""
    from agy_capacity import CapacityError, change_capacity
    if not account_runtime:
        raise HTTPException(503, 'capacity_pending')
    if (account_id < 1 or not re.fullmatch(r'[a-f0-9]{32}', body.operation_id)
            or not 1 <= body.before <= 64 or not 1 <= body.target <= 64):
        raise HTTPException(400, 'capacity_changed')
    try:
        with UPDATE_GATE.admission('agy-capacity'):
            if agy_placement:
                agy_placement.capacity(account_id, body.operation_id, body.before, body.target, body.phase)
            else:
                change_capacity(account_runtime, account_id, body.operation_id, body.before, body.target, body.phase)
    except CapacityError as error:
        raise HTTPException(409, str(error)) from None
    except (ValueError, KeyError, OSError, RuntimeError, DockerException):
        raise HTTPException(503, 'capacity_pending') from None
    return {'ok': True, 'operation_id': body.operation_id}


@app.get("/internal/v3/native-captures/{account_id}/{attempt_id}")
def v3_native_capture(account_id: int, attempt_id: str, platform: str = 'claude_code'):
    """按唯一账号绑定读取私有组装快照，保持环境休眠状态。

    :param account_id: 网关账号 ID。
    :param attempt_id: 当前诊断尝试 UUID。
    :param platform: 已保存诊断所属账号平台。
    :return: 已脱敏快照；缺失 404，损坏或读取失败 503。
    """
    if not V3_ENABLED or not account_runtime:
        raise HTTPException(404)
    if platform not in {'claude_code','antigravity'}:
        raise HTTPException(400,'采集平台无效')
    if platform=='antigravity':
        try:
            row=lookup_agy_environment(account_runtime,account_id)
            if not row:raise HTTPException(404,'AGY账号环境未登记')
            if agy_placement:
                with agy_placement.current(account_id) as (current, assignment):
                    if assignment['kind'] == 'ssh':
                        result = agy_placement.exact(current, assignment, 'agy-capture-read', attempt_id=attempt_id)
                        if result.get('attempt_id') != attempt_id:
                            raise ValueError('AGY 节点采集尝试已变化')
                        if result.get('state') == 'missing':
                            raise FileNotFoundError
                        if result.get('state') == 'expired':
                            raise TimeoutError
                        if result.get('state') != 'available' or not isinstance(result.get('snapshot'), dict):
                            raise ValueError('AGY 节点采集回执待核对')
                        return result['snapshot']
                    return read_agy_snapshot(account_runtime._root(current),account_id,attempt_id)
            return read_agy_snapshot(account_runtime._root(row),account_id,attempt_id)
        except TimeoutError:raise HTTPException(410,'采集文件已超过七天保留期')
        except FileNotFoundError:raise HTTPException(404,'采集文件缺失、尚未生成或已清理')
        except (ValueError,RuntimeError,OSError):raise HTTPException(503,'采集文件读取失败')
    connection = get_db()
    try:
        rows = connection.execute("SELECT e.* FROM account_environments e JOIN accounts a ON a.id=e.account_id "
            "WHERE a.cc2api_account_id=? AND a.deleted_at IS NULL", (account_id,)).fetchall()
    finally:
        connection.close()
    if len(rows) != 1:
        raise HTTPException(409, "账号没有唯一的 v3 环境绑定")
    try:
        remote=_remote_environment_result(dict(rows[0]),'environment-capture-read',{'attempt_id':attempt_id})
        if remote is not None:
            if remote.get('state')=='expired':
                raise CaptureExpired('原Node采集已过保留期')
            if remote.get('state')=='missing':
                raise FileNotFoundError('原Node采集尚未生成或已清理')
            if remote.get('state')!='available' or not isinstance(remote.get('snapshot'),dict):
                raise ValueError('原Node采集回执需要核对')
            return remote['snapshot']
        return read_capture(account_runtime._root(dict(rows[0])), account_id, attempt_id)
    except (CaptureExpired,TimeoutError):
        raise HTTPException(410, "采集文件已超过七天保留期")
    except FileNotFoundError:
        raise HTTPException(404, "采集文件缺失、尚未生成或已清理")
    except (ValueError, OSError):
        raise HTTPException(503, "采集文件读取失败")


class AgyIngressIn(BaseModel):
    """受信网关独立入站旁路，代次与内容均在写入前核对。"""
    model_config=ConfigDict(extra='forbid')
    environment_generation: StrictInt
    ingress: dict


@app.post('/internal/v3/agy-ingress/{account_id}/{attempt_id}')
def v3_agy_ingress(account_id: int, attempt_id: str, body: AgyIngressIn):
    """只发布已绑定账号的有界脱敏入口，不启动环境。@param account_id 网关账号。@param attempt_id 原尝试。@param body 冻结代次及预览。@return 保存状态。"""
    if not V3_ENABLED or not account_runtime:raise HTTPException(404)
    try:
        row=lookup_agy_environment(account_runtime,account_id)
        if not row:raise HTTPException(404,'AGY账号环境未登记')
        with account_runtime.environment_lock(row['environment_id']):
            row=lookup_agy_environment(account_runtime,account_id)
            if row['generation']!=body.environment_generation:raise HTTPException(409,'采集环境代次已改变')
            fingerprint=json.loads(row['fingerprint_json'])
            if not native_capture_enabled(fingerprint):raise HTTPException(409,'账号内容采集已关闭')
            if agy_placement:
                assignment = agy_placement.store.agy_assignment(account_id)
                if assignment['phase'] != 'ready' and not agy_placement.store.agy_draining(account_id, assignment['revision']):
                    raise HTTPException(409,'采集环境正在迁移收口')
                if assignment['kind'] == 'ssh':
                    result = agy_placement.exact(row, assignment, 'agy-ingress', attempt_id=attempt_id, ingress=body.ingress)
                    if result.get('attempt_id') != attempt_id or result.get('state') != 'saved':
                        raise ValueError('AGY 节点入站采集未确认')
                    return {'state':'saved'}
            save_agy_ingress(account_runtime._root(row)/'flows/api/agy-prepared',account_id,attempt_id,body.ingress)
    except (ValueError,RuntimeError,OSError,TypeError):raise HTTPException(503,'AGY入口快照保存失败')
    return {'state':'saved'}


@app.post('/internal/v3/agy-environments/{account_id}/prepare-deletion')
def prepare_agy_environment_deletion(account_id: int, body: dict) -> dict:
    """在网关删除前持久登记并静默专属环境。@param account_id 网关账号。@param body 网关租约及重试来源。@return 准备回执。"""
    if not agy_placement:
        raise HTTPException(503, 'AGY 运行环境管理暂不可用')
    try:
        with UPDATE_GATE.admission('agy-environment-retirement'):
            agy_placement.prepare_deletion(account_id, body)
            return {'ok': True}
    except (ValueError, RuntimeError, OSError, DockerException):
        raise HTTPException(409, 'AGY 原环境仍有活动或清理待重试') from None


@app.post('/internal/v3/agy-environments/{account_id}/retirement')
def finish_agy_environment_deletion(account_id: int) -> dict:
    """凭网关删除事实确认专属环境清理。@param account_id 网关账号。@return 原环境清理回执。"""
    if not agy_placement:
        raise HTTPException(503, 'AGY 运行环境管理暂不可用')
    try:
        with UPDATE_GATE.admission('agy-environment-retirement'):
            return {'retired': agy_placement.finish_deletion(account_id)}
    except (ValueError, RuntimeError, OSError, DockerException):
        raise HTTPException(503, 'AGY 环境清理待重试') from None


@app.post('/internal/v3/agy-environments/{account_id}')
def v3_agy_environment(account_id: int, prepare: bool = False) -> dict:
    """登记环境并按需申请后台绑定。@param account_id 网关账号。@param prepare 是否申请预热绑定。@return 当前归属与准备状态。"""
    if not account_runtime:
        raise HTTPException(404, 'AGY 运行环境未启用')
    from agy_environment import BackgroundPreparationDeferred, background_wake, lookup, register_ready, transport
    try:
        with UPDATE_GATE.admission('agy-environment-preparation'):
            try:
                row = register_ready(account_runtime, account_id)
            except ValueError:
                raise HTTPException(409, 'AGY 账号尚未完成凭据登记') from None
            result = {'environment_id': row['environment_id'], 'generation': row['generation']}
            if not prepare:
                return {**result, 'state': 'registered'}
            try:
                if agy_placement:
                    binding = agy_placement.transport(account_id, wake=False, background=True)
                else:
                    with account_runtime.environment_lock(row['environment_id']):
                        current = lookup(account_runtime, account_id)
                        if current is None or current['environment_id'] != row['environment_id']:
                            raise ValueError('AGY 环境归属已变化')
                        config = account_runtime.gateway._request('GET', f'/admin/runtime/accounts/{account_id}/config')
                        wake = background_wake(current, config)
                        binding = transport(account_runtime, account_id, wake=wake, allow_eviction=False)
            except RuntimeCapacityUnavailable:
                return {**result, 'state': 'unprepared', 'reason': 'waiting_capacity'}
            except BackgroundPreparationDeferred as error:
                return {**result, 'state': 'unprepared', 'reason': str(error)}
            except (ValueError, RuntimeError, OSError, DockerException):
                # 创建角色可能已经推进代次，失败必须和当前卡片归属一致。
                current = lookup(account_runtime, account_id)
                if current and current['environment_id'] == result['environment_id']:
                    result['generation'] = current['generation']
                return {**result, 'state': 'failed', 'reason': 'environment_prepare_failed'}
            if binding is None:
                return {**result, 'state': 'unprepared', 'reason': 'environment_unavailable'}
            return {'environment_id': binding['environment_id'], 'generation': binding['generation'],
                'state': 'bound', 'binding': binding}
    except (RuntimeError, OSError, sqlite3.Error):
        raise HTTPException(503, 'AGY 环境登记暂不可用') from None


def _transport_install_blocked(account: dict) -> bool:
    # 中央开放后各环境仍处于原安装范围。旧调度请求和迟到回执都等候新绑定就绪。
    record = tui_install_record(account_runtime)
    if not record:
        return False
    if cluster_service:
        assignment = cluster_service.store.assignment(account['id'])
        if assignment['kind'] == 'ssh':
            node = cluster_service.store.get(assignment['node_id'])
            if not tui_install_node(record, node):
                return False
            prepared = json.loads(node['preparation_json'] or '{}')
            return prepared.get('state') != 'prepared' or prepared.get('release') != record['control_release']
    entry = next((identifier for identifier, origin in record['environments'].items()
        if origin['account_id'] == account['id'] and origin['gateway_account_id'] == account['cc2api_account_id']), None)
    if entry is None:
        return False
    from system_update_contract import safe_read, strict_json
    connection = account_runtime.database()
    try:
        row = connection.execute('SELECT * FROM account_environments WHERE environment_id=? AND account_id=?',
            (entry, account['id'])).fetchone()
    finally:
        connection.close()
    if row is None:
        return True
    try:
        done = strict_json(safe_read(account_runtime._root(dict(row)) / 'runtime/account-rollout.json', private=True))
    except FileNotFoundError:
        return True
    if (done.get('operation_id') != record['operation_id'] or done.get('environment_id') != entry
            or done.get('original_generation') != record['environments'][entry]['generation']
            or done.get('completed') is not True):
        return True
    if (done.get('stopped') is True and row['state'] == 'stopped' and row['generation'] == done.get('generation')
            and not any(row[key] for key in ('container_id', 'sender_container_id', 'network_container_id'))):
        return False
    generation = done.get('next_generation')
    return (type(generation) is not int or generation <= done['original_generation']
        or generation > row['generation'])


@app.get("/internal/v3/transport/{account_id}")
def v3_transport(account_id: int, wake: bool = True, tui_previous_release: bool = False,
                 tui_oauth_profile: bool = False, prepare_tui: bool = False,
                 tui_rollback_generation: Annotated[int | None, Query(ge=0)] = None):
    """解析唯一绑定账号并返回受限发送实例。
    :param account_id: Gateway 账号。:param wake: 是否唤醒环境。
    :param tui_previous_release: 是否接受原版回执绑定。:param tui_oauth_profile: 是否读取 V2 OAuth 画像。
    :param prepare_tui: 从 V2 保存或准备入口准备当前账号的交互 CLI。
    :param tui_rollback_generation: 仅回切时使用的旧登记代次，零表示历史无代次格式。
    :return: 私有传输绑定、回切核验或空值。
    """
    if not account_runtime:
        raise HTTPException(404)
    configuration = account_runtime.gateway._request('GET', f'/admin/runtime/accounts/{account_id}/config')
    if prepare_tui and (not wake or configuration.get('platform') != 'claude_code'
                        or configuration.get('auth_type') != 'oauth' or configuration.get('status') != 'active'):
        raise HTTPException(409, '直发准备需要当前活跃的受管 Claude 账号')
    if tui_rollback_generation is not None and (wake or not V3_ENABLED or not cluster_service
            or configuration.get('request_backend') != 'tui_v2'):
        raise HTTPException(409, '回切核验需要原 V2 账号与只读绑定')
    if configuration.get('platform') == 'antigravity':
        from agy_environment import transport as agy_transport
        from agy_tool_continuation import configured_binding
        try:
            binding = agy_placement.transport(account_id, wake=wake) if agy_placement else agy_transport(account_runtime, account_id, wake=wake)
            return configured_binding(account_runtime.data, binding)
        except (ValueError, RuntimeError, OSError, DockerException):
            raise HTTPException(503, 'AGY账号环境未就绪或需要维护') from None
    connection = get_db()
    try:
        rows = connection.execute("SELECT * FROM accounts WHERE cc2api_account_id=? AND deleted_at IS NULL",
            (account_id,)).fetchall()
    finally:
        connection.close()
    if len(rows) != 1:
        raise HTTPException(409, "账号没有唯一的 v3 环境绑定")
    account = dict(rows[0])
    preparation = {'prepare_tui': True} if prepare_tui else {}
    try:
        if tui_rollback_generation is None and _transport_install_blocked(account):
            raise HTTPException(503, '账号环境正在安装系统更新')
        if cluster_service and cluster_service.store.assignment(account['id'])['kind'] == 'ssh':
            if not wake:
                binding = cluster_service.existing_remote_transport(account, account_runtime,
                    allow_previous_release=tui_previous_release and configuration.get('request_backend') == 'tui_v2')
            else:
                if credential_ownership:
                    credential_ownership.guard(account)
                binding = cluster_service.prepare_remote(account, account_runtime, cc2api_client, _quota_identity(account),
                                                         **preparation)
        elif not wake:
            placement = (lambda current: cluster_service.admit_local(current, allow_node_drain=True)) if cluster_service else None
            binding = account_runtime.existing_transport(account, placement_check=placement)
        else:
            binding = account_runtime.transport(account, effective_claude_code_version(), **preparation)
        if tui_rollback_generation is not None:
            return cluster_service.tui_rollback_status(account, account_runtime, binding, tui_rollback_generation)
        if binding and configuration.get('request_backend') == 'tui_v2':
            if tui_oauth_profile and configuration.get('auth_type') == 'oauth':
                profile = account_runtime.tui_oauth_profile(account)
                if profile is not None:
                    binding = {**binding, 'tui_oauth_profile': profile}
            if cluster_service:
                proofs = cluster_service.tui_transport_predecessors(account, account_runtime, binding)
                if proofs:
                    binding = {**binding, 'tui_predecessors': proofs}
        return binding
    except NativePreparationBlocked as error:
        raise HTTPException(503, "原生运行时资源预算不满足，请调整后重试",
            headers={'x-v3-runtime-reason': error.reason}) from None
    except (ValueError, RuntimeError, OSError, DockerException):
        raise HTTPException(503, "账号环境未就绪或需要维护")


def _v3_environment_summary(row: dict, ownerships: dict, native_preparations: dict,
                            native_preparation_error: str | None) -> dict:
    """汇总单个环境的只读状态，数据库连接和维护锁保持独立。

    :param row: 本轮环境行。
    :param ownerships: 本轮凭据归属摘要。
    :param native_preparations: 本轮原生准备快照。
    :param native_preparation_error: 快照读取错误。
    :return: 原合同的公开环境投影。
    """
    from agy_environment import lookup_environment, summary as agy_summary
    from agy_kernel_selection import state as agy_kernel_state
    agy = lookup_environment(account_runtime, row['environment_id'])
    if agy:
        result = agy_placement.summary(agy) if agy_placement else agy_summary(account_runtime, agy)
        result['agy_kernel'] = agy_kernel_state(account_runtime, agy, result.pop('agy_effective_kernel', None))
        gateway_id = agy['gateway_account_id']
        observation = native_preparations.get(gateway_id, {})
        runtime = result.setdefault('agy_runtime', {})
        same_environment = (observation.get('environment_id') == result['environment_id']
                            and observation.get('generation') == result['generation'])
        if not result['busy'] and not runtime.get('active'):
            if same_environment and observation.get('state') == 'disabled':
                runtime.update(state='disabled', preparation_reason='account_disabled')
            elif (runtime.get('state') in ('unprepared', 'ready', 'unknown')
                    and observation.get('state') in ('unprepared', 'failed')):
                if same_environment and runtime.get('idle_workers', 0) == 0:
                    runtime.update(state=observation['state'], preparation_reason=observation.get('reason'))
                elif observation.get('scope') == 'account' and observation.get('account_id') == gateway_id:
                    # 账号层只能说明凭据或编排为何暂不可用，进程状态继续以原环境观测为准。
                    runtime['preparation_reason'] = observation.get('reason')
        return result
    account = None
    row['credential_ownership'] = ownerships.get(row['account_id'])
    if cluster_service and row['account_id'] is None:
        try:
            placement=cluster_service.draft_node(environment_id=row['environment_id'])
        except Exception:
            placement={'phase':'reconcile'}
        if placement is not None:
            row.update(login_draft=True,node_observed=False,node_message='登录草稿由原节点管理，请在任务账号页继续登录或完整清理',
                role_status={'cli':'unknown','sender':'unknown','network':'unknown'},busy=False,
                can_reprofile=False,reprofile_message='请通过原登录草稿入口操作',identity_status='原节点登录草稿',
                cli_versions=[],run_window=None,gateway_account_id=None,request_backend=None,native_preparation=None,
                native_kernel=None,criu=None,content_capture=None)
            if placement.get('node_id') is not None:
                row['node']={key:placement[key] for key in ('node_id','node_key','node_name','kind','enabled')}
            try:
                operation=_remote_draft_record(row)
                if operation is None or operation['record']['scope'] is None:
                    raise ValueError('原草稿资源准备结果需要核对')
                observed=cluster_draft_logins.summary(operation['operation_id'])
                row.update(state=observed['state'],node_observed=True)
                row['role_status']['cli']=observed['container_status']
            except Exception:
                row['state']='reconcile'
            row['fingerprint']=json.loads(row.pop('fingerprint_json'))
            return row
    if row['account_id'] is not None:
        connection = get_db()
        try:
            account = connection.execute('SELECT * FROM accounts WHERE id=?', (row['account_id'],)).fetchone()
        finally:
            connection.close()
    row['gateway_account_id'] = account['cc2api_account_id'] if account else None
    observation = native_preparations.get(row['gateway_account_id'])
    backend = observation.get('request_backend') if observation else None
    row['request_backend'] = backend if backend in ('legacy', 'native293', 'tui_v2') else None
    if cluster_service and row['account_id'] is not None:
        row['node'] = cluster_service.store.assignment(row['account_id'])
        if row['node']['kind'] == 'ssh':
            row.update(cluster_service.remote_summary(row, account_runtime, effective_claude_code_version(), observation))
            row['fingerprint'] = json.loads(row.pop('fingerprint_json'))
            row['run_window'] = _account_run_window(dict(account), public=True, zone=row['fingerprint']['tz']) if account else None
            row['native_preparation'] = None
            return row
    row["role_status"] = account_runtime.role_status(row)
    if row['request_backend'] == 'tui_v2':
        row['tui_runtime'] = account_runtime.tui_runtime_summary(row)
    blocker = account_runtime.reprofile_blocker(row)
    row["fingerprint"] = json.loads(row.pop("fingerprint_json"))
    row["run_window"] = _account_run_window(dict(account), public=True, zone=row["fingerprint"]["tz"]) if account else None
    row['native_preparation'] = account_runtime.native_preparation_summary(row, dict(account) if account else None, native_preparations, native_preparation_error)
    row["physical_features"] = physical_features_summary(row,
        account_runtime._root(row) / "runtime/physical-features.json", time.time())
    with account_runtime.lock:
        row["busy"] = bool(account_runtime.environment_jobs(row["environment_id"]))
    try:
        with ExitStack() as locks:
            # 列表只取可立即获得的一致快照，不能等待登录或同步持有的维护锁。
            for guard in (_oauth_owner_lock(row["name"]), _profile_lock(row["name"]),
                    account_runtime.environment_lock(row["environment_id"])):
                if not guard.acquire(blocking=False):
                    raise RuntimeBusy("账号正在维护，设备身份待核对")
                locks.callback(guard.release)
            identity = account_runtime.read_cli_identity(row, effective_claude_code_version())
        row["identity_status"] = ("已确认 CLI 本地设备身份" if ":config.userID" in identity["source"]
            else "已观测 CLI 设备身份")
    except ValueError as error:
        row["identity_status"] = str(error)
    row["can_reprofile"] = blocker is None
    row["reprofile_message"] = blocker
    try:
        row["native_kernel"] = native_kernel_status(account_runtime, row)
    except (OSError, ValueError, TypeError):
        row["native_kernel"] = None
    row['native_kernels'] = {'2.1.293': row['native_kernel']}
    row["platform_release"] = account_runtime.release_id
    row['content_capture'] = None
    row['criu'] = None
    if account and account['cc2api_account_id'] is not None:
        guard = account_runtime.environment_lock(row['environment_id'])
        if guard.acquire(blocking=False):
            try:
                current, _ = _content_capture_account(row['environment_id'])
                row['content_capture'] = read_content_capture(account_runtime, current,
                    native_preparations.get(current.get('gateway_account_id')))
                try:
                    row['criu'] = read_criu(account_runtime, current,
                        native_preparations.get(current.get('gateway_account_id')))
                except (DockerException, OSError, ValueError, RuntimeError, TypeError):
                    row['criu'] = {'schema_version': 1, 'state': 'unknown', 'reason': 'read_failed'}
            except (HTTPException, OSError, ValueError, RuntimeError):
                pass
            finally:
                guard.release()
    try:
        row["runtime_release"] = role_release(account_runtime, row)
        row["runtime_release_error"] = None
    except (OSError, ValueError):
        row["runtime_release"] = None
        row["runtime_release_error"] = "账号镜像来源待对账"
    row["cli_versions"] = sorted(path.name for path in (account_runtime._root(row) / "cli").glob("*/.ready") for path in [path.parent])
    return row


@app.get("/api/environments")
def v3_environments(agy_accounts: Annotated[list[int] | None, Query()] = None) -> list[dict]:
    """列出未删除账号和登录草稿的环境，排除服务秘密和凭据。

    :param agy_accounts: 账号页本批需要读取的反重力网关账号。
    :return: 按名称排序的环境状态及固化基础参数。
    """
    if not account_runtime:
        return []
    connection = get_db()
    try:
        # AGY 和未提交的登录草稿都没有工程账号 ID，按平台映射排除已退役环境。
        active_agy = ("AND NOT EXISTS (SELECT 1 FROM platform_api_environments p JOIN agy_node_assignments b "
            "ON b.account_id=p.gateway_account_id WHERE p.environment_id=e.environment_id AND b.phase='retired') "
            if agy_placement is not None else "")
        scope = ''
        if agy_accounts:
            scope = (" AND EXISTS (SELECT 1 FROM platform_api_environments p WHERE p.environment_id=e.environment_id"
                " AND p.platform='antigravity' AND p.gateway_account_id IN ("
                + ','.join('?' for _ in agy_accounts) + ')) ')
        rows = [dict(row) for row in connection.execute(
            "SELECT e.* FROM account_environments e WHERE e.state<>'retired' AND (e.account_id IS NULL OR EXISTS ("
            "SELECT 1 FROM accounts a WHERE a.id=e.account_id AND a.deleted_at IS NULL)) " + active_agy + scope
            + "ORDER BY e.name", tuple(agy_accounts or ())
        )]
    finally:
        connection.close()
    ownerships = credential_ownership.summaries() if credential_ownership else {}
    native_preparations, native_preparation_error = account_runtime.native_preparation_snapshots()
    if not rows:
        return []
    # Docker读取可跨环境并行；按输入顺序收集结果，保持列表顺序和错误合同。
    with ThreadPoolExecutor(max_workers=min(3, len(rows)), thread_name_prefix='environment-summary') as pool:
        futures = [pool.submit(copy_context().run, _v3_environment_summary, row, ownerships,
            native_preparations, native_preparation_error) for row in rows]
        environments = [future.result() for future in futures]
    agy_environments = [row for row in environments if row.get('platform') == 'antigravity']
    if agy_environments and cc2api_client:
        try:
            names = {account['id']: account['name'] for account in cc2api_client.list_accounts(platform='antigravity')
                if account.get('platform') == 'antigravity' and type(account.get('id')) is int
                and isinstance(account.get('name'), str) and account['name']}
        except (ConnectionError, ValueError):
            names = {}
        for row in agy_environments:
            row['gateway_account_name'] = names.get(row['gateway_account_id'])
    return environments


@app.post("/api/environments/{environment_id}/physical-features/refresh")
def refresh_v3_physical_features(environment_id: str) -> dict:
    """显式采集空闲环境特征，失败不覆盖已有观察或创建容器。

    :param environment_id: 持久环境标识。
    :return: 成功结果；停止/占用/归属冲突返回 409。
    """
    if not account_runtime:
        raise HTTPException(404, "v3 环境未启用")
    connection = get_db()
    try:
        environment = connection.execute("SELECT e.* FROM account_environments e WHERE e.environment_id=? "
            "AND (e.account_id IS NULL OR EXISTS(SELECT 1 FROM accounts a "
            "WHERE a.id=e.account_id AND a.deleted_at IS NULL))", (environment_id,)).fetchone()
    finally:
        connection.close()
    if environment is None:
        raise HTTPException(404, "环境不存在")
    row = dict(environment)
    try:
        with ExitStack() as locks:
            for guard in (_oauth_owner_lock(row["name"]), _profile_lock(row["name"]),
                    account_runtime.environment_lock(environment_id)):
                if not guard.acquire(blocking=False):
                    raise RuntimeBusy("账号正在维护，请稍后刷新实测")
                locks.callback(guard.release)
            # 锁前的列表快照可能已被重建替换，采集必须使用锁内当前代次。
            connection = get_db()
            try:
                current = connection.execute("SELECT e.* FROM account_environments e WHERE e.environment_id=? "
                    "AND (e.account_id IS NULL OR EXISTS(SELECT 1 FROM accounts a "
                    "WHERE a.id=e.account_id AND a.deleted_at IS NULL))", (environment_id,)).fetchone()
            finally:
                connection.close()
            if current is None:
                raise HTTPException(404, "环境不存在")
            remote=_remote_environment_result(dict(current),'environment-physical-refresh')
            if remote is None:
                account_runtime.refresh_physical_features(dict(current))
    except (ValueError, RuntimeError) as error:
        raise HTTPException(409, str(error)) from None
    except (DockerException, RequestException, OSError):
        raise HTTPException(503, "容器暂时不可读取，已保留上次观察") from None
    return {"ok": True}


class ContentCaptureOperation(BaseModel):
    """管理员冻结的账号采集选择与环境版本。"""

    model_config = ConfigDict(extra='forbid')
    enabled: StrictBool
    expected_generation: StrictInt
    expected_revision: StrictStr


def _content_capture_account(environment_id: str) -> tuple[dict, dict]:
    connection = get_db()
    try:
        row = connection.execute('SELECT e.*, a.cc2api_account_id AS gateway_account_id FROM account_environments e JOIN accounts a ON a.id=e.account_id '
            'WHERE e.environment_id=? AND a.deleted_at IS NULL AND a.cc2api_account_id IS NOT NULL '
            'AND (SELECT COUNT(*) FROM accounts b WHERE b.cc2api_account_id=a.cc2api_account_id '
            'AND b.deleted_at IS NULL)=1', (environment_id,)).fetchone()
        account = connection.execute('SELECT * FROM accounts WHERE id=?', (row['account_id'],)).fetchone() if row else None
    finally:
        connection.close()
    if row is None or account is None:
        raise HTTPException(404, '账号没有唯一的 V3 环境绑定')
    return dict(row), dict(account)


@app.post('/api/environments/{environment_id}/native-preparation')
def v3_request_native_preparation(environment_id: str) -> dict:
    """显式重试当前环境的原生准备，仅入队。

    :param environment_id: 当前可见环境。
    :return: 后台入队及当前安全准备摘要。
    """
    row, account = _content_capture_account(environment_id)
    if row['state'] not in ('ready', 'stopped'):
        raise HTTPException(409, '环境正在维护，请完成后重试')
    try:
        configuration = cc2api_client._request('GET', f"/admin/runtime/accounts/{account['cc2api_account_id']}/config")
        if configuration.get('request_backend') != 'native293':
            raise HTTPException(409, '请先选择原生运行时')
        return cc2api_client._request('POST', f"/admin/accounts/{account['cc2api_account_id']}/native-preparation?wake=true", {})
    except (ValueError, RuntimeError, RequestException, OSError):
        raise HTTPException(503, '原生准备暂不可用，请稍后重试') from None


@app.get('/api/environments/{environment_id}/content-capture')
def v3_content_capture(environment_id: str) -> dict:
    """只读采集开关及实际配置版本。

    :param environment_id: 唯一环境标识。
    :return: 后续请求的配置与当前生效状态。
    """
    if not account_runtime:
        raise HTTPException(404)
    from agy_environment import capture as agy_capture, lookup_environment
    with account_runtime.environment_lock(environment_id):
        agy = lookup_environment(account_runtime, environment_id)
        if agy:
            try:
                handled, value = agy_placement.control(agy, 'capture-read') if agy_placement else (False, None)
                return value if handled else agy_capture(account_runtime, agy)
            except (ValueError, RuntimeError, OSError):
                raise HTTPException(409, 'AGY 采集配置暂不可读取') from None
    snapshots, _ = account_runtime.native_preparation_snapshots()
    try:
        with account_runtime.environment_lock(environment_id):
            row, _ = _content_capture_account(environment_id)
            remote=_remote_environment_result(row,'environment-capture-settings',{'observation':snapshots.get(row.get('gateway_account_id'))})
            if remote is not None:
                return remote
            return read_content_capture(account_runtime, row, snapshots.get(row.get('gateway_account_id')))
    except (ValueError, RuntimeError) as error:
        raise HTTPException(409, str(error)) from None
    except (DockerException, RequestException, OSError):
        raise HTTPException(503, '采集配置暂时不可读取，请刷新核对') from None


@app.post('/api/environments/{environment_id}/content-capture')
def v3_set_content_capture(environment_id: str, body: ContentCaptureOperation) -> dict:
    """按原账号锁顺序在空闲维护中应用采集选择。

    :param environment_id: 唯一环境标识。
    :param body: 目标选择及页面冻结版本。
    :return: 实际配置；占用、过期及恢复状态分别说明。
    """
    if not account_runtime:
        raise HTTPException(404)
    from agy_environment import capture as agy_capture, lookup_environment
    with account_runtime.environment_lock(environment_id):
        agy = lookup_environment(account_runtime, environment_id)
        if agy:
            try:
                with UPDATE_GATE.admission('agy-content-capture'):
                    handled, value = agy_placement.control(agy, 'capture-set', body.model_dump()) if agy_placement else (False, None)
                    return value if handled else agy_capture(account_runtime, agy, body.model_dump())
            except (ValueError, RuntimeError) as error:
                raise HTTPException(409, str(error)) from None
    _, original = _content_capture_account(environment_id)
    try:
        with UPDATE_GATE.admission('environment-content-capture'):
            with _oauth_owner_lock(original['name']), _profile_lock(original['name']):
                with account_runtime.environment_lock(environment_id):
                    row, account = _content_capture_account(environment_id)
                    if account['id'] != original['id'] or account['name'] != original['name']:
                        raise ValueError('账号环境归属已变化，请重新读取')
                    remote=_remote_environment_result(row,'environment-capture-set',body.model_dump())
                    if remote is not None:
                        return remote
                    return set_content_capture(account_runtime, row, account, body.enabled,
                        body.expected_generation, body.expected_revision)
    except (ValueError, RuntimeError) as error:
        raise HTTPException(409, str(error)) from None
    except (DockerException, RequestException, OSError):
        raise HTTPException(503, '采集切换尚未完成，请重新读取实际状态') from None


@app.get('/api/environments/{environment_id}/native-kernel/releases')
def v3_native_kernel_releases(environment_id: str) -> dict:
    """返回独立内核版本发现入口的退役说明。

    :param environment_id: 历史客户端传入的环境标识。
    :return: HTTP410及平台统一管理说明。
    """
    raise HTTPException(410, '请求内核由平台版本统一管理，请通过系统更新升级或回退平台')


class CriuOperation(ContentCaptureOperation):
    """CRIU账号选择及页面冻结的代次和配置摘要。"""


@app.get('/api/environments/{environment_id}/criu')
def v3_criu(environment_id: str) -> dict:
    """只读恢复配置及真实状态。@param environment_id 唯一环境。@return 版本化安全摘要。"""
    if not account_runtime:
        raise HTTPException(404)
    snapshots, _ = account_runtime.native_preparation_snapshots()
    try:
        with account_runtime.environment_lock(environment_id):
            row, _ = _content_capture_account(environment_id)
            remote=_remote_environment_result(row,'environment-criu-settings',{'observation':snapshots.get(row.get('gateway_account_id'))})
            if remote is not None:
                return remote
            return read_criu(account_runtime, row, snapshots.get(row.get('gateway_account_id')))
    except (ValueError, RuntimeError) as error:
        raise HTTPException(409, str(error)) from None
    except (DockerException, RequestException, OSError):
        raise HTTPException(503, 'CRIU配置暂时不可读取，请刷新核对') from None


@app.post('/api/environments/{environment_id}/criu')
def v3_set_criu(environment_id: str, body: CriuOperation) -> dict:
    """沿原维护门禁应用账号恢复选择。@param environment_id 唯一环境。@param body 冻结选择及CAS。@return 重建后实际配置。"""
    if not account_runtime:
        raise HTTPException(404)
    _, original = _content_capture_account(environment_id)
    try:
        with UPDATE_GATE.admission('environment-criu'):
            with _oauth_owner_lock(original['name']), _profile_lock(original['name']):
                with account_runtime.environment_lock(environment_id):
                    row, account = _content_capture_account(environment_id)
                    if account['id'] != original['id'] or account['name'] != original['name']:
                        raise ValueError('账号环境归属已变化，请重新读取')
                    remote=_remote_environment_result(row,'environment-criu-set',body.model_dump())
                    if remote is not None:
                        return remote
                    return set_criu(account_runtime, row, account, body.enabled,
                        body.expected_generation, body.expected_revision)
    except (ValueError, RuntimeError) as error:
        raise HTTPException(409, str(error)) from None
    except (DockerException, RequestException, OSError):
        raise HTTPException(503, 'CRIU切换尚未完成，请重新读取实际状态') from None


class CpuResourceOperation(BaseModel):
    """页面冻结的角色CPU设置与并发前置条件。"""

    model_config = ConfigDict(extra='forbid')
    expected_generation: StrictInt
    expected_revision: StrictStr
    cpus: dict[Literal['cli', 'sender', 'network'], StrictFloat | StrictInt]


def _remote_environment_result(row: dict, operation: str, body: dict | None = None) -> dict | None:
    """按原人工归属路由管理操作，独立账号和暂停节点保持原管理能力。

    :param row: 已解析的正式账号环境。
    :param operation: 固定Node管理操作。
    :param body: 原公共接口的冻结参数。
    :return: 所属Node结果；本机和原NULL草稿返回None。
    """
    if agy_placement and operation in ('environment-cpu-read', 'environment-cpu-set') and row.get('account_id') is None:
        from agy_environment import lookup_environment
        agy = lookup_environment(account_runtime, row['environment_id'])
        if agy:
            handled, result = agy_placement.control(agy, operation.removeprefix('environment-'), body)
            return result if handled else None
    if (cluster_service and account_runtime and row.get('account_id') is not None
            and cluster_service.store.assignment(row['account_id'])['kind']=='ssh'):
        if operation in ('environment-capture-set','environment-criu-set') and credential_ownership:
            credential_ownership.guard(credential_ownership._account(row['account_id']))
        return RemoteEnvironmentControl(cluster_service,account_runtime,cc2api_client,_quota_identity).call(row,operation,body)
    return None


def _managed_environment(environment_id: str) -> dict:
    """查找仍可管理的工程或平台环境。@param environment_id 原环境标识。@return 当前环境行。"""
    connection = get_db()
    try:
        row = connection.execute("SELECT e.* FROM account_environments e WHERE e.environment_id=? AND e.state<>'retired' "
            "AND (e.account_id IS NULL OR EXISTS(SELECT 1 FROM accounts a WHERE a.id=e.account_id "
            "AND a.deleted_at IS NULL))", (environment_id,)).fetchone()
    finally:
        connection.close()
    if row is None:
        raise HTTPException(404, "环境不存在")
    return dict(row)


@app.get("/api/environments/{environment_id}/cpu-resources")
def v3_cpu_resources(environment_id: str) -> dict:
    """读取固定角色CPU额度，不唤醒环境。

    :param environment_id: 环境标识。
    :return: 当前额度与保存操作所需的版本摘要。
    """
    if not account_runtime:
        raise HTTPException(404)
    try:
        with account_runtime.environment_lock(environment_id):
            row=_managed_environment(environment_id)
            remote=_remote_environment_result(row,'environment-cpu-read')
            if remote is not None:
                return remote
            return read_cpu_resources(account_runtime, row)
    except (ValueError, RuntimeError) as error:
        raise HTTPException(409, str(error)) from None
    except (DockerException, OSError):
        raise HTTPException(503, "CPU资源暂时不可读取，请刷新核对") from None


@app.post("/api/environments/{environment_id}/cpu-resources")
def v3_set_cpu_resources(environment_id: str, body: CpuResourceOperation) -> dict:
    """在线应用角色CPU配置，并保存重建时使用的策略。

    :param environment_id: 环境标识。
    :param body: 角色额度及冻结版本。
    :return: 校验后的实际CPU额度。
    """
    if not account_runtime:
        raise HTTPException(404)
    try:
        with UPDATE_GATE.admission('environment-cpu'):
            with account_runtime.environment_lock(environment_id):
                row=_managed_environment(environment_id)
                remote=_remote_environment_result(row,'environment-cpu-set',body.model_dump())
                if remote is not None:
                    return remote
                return set_cpu_resources(account_runtime, row,
                    body.expected_generation, body.expected_revision, body.cpus)
    except (ValueError, RuntimeError) as error:
        raise HTTPException(409, str(error)) from None
    except (DockerException, OSError):
        raise HTTPException(503, "CPU调整暂时未完成，请重新读取实际额度") from None


@app.post("/api/environments/{environment_id}/native-kernel")
def v3_native_kernel(environment_id: str) -> dict:
    """返回独立内核操作入口的退役说明。

    :param environment_id: 历史客户端传入的环境标识。
    :return: HTTP410及平台统一管理说明。
    """
    raise HTTPException(410, '请求内核由平台版本统一管理，请通过系统更新升级或回退平台')


class AgyKernelSelection(BaseModel):
    """绑定原环境代次、原选择及目标制品摘要。"""

    model_config = ConfigDict(extra='forbid')
    expected_generation: StrictInt
    expected_kernel: StrictStr | None
    kernel: StrictStr | None


class AgyKernelPresetSelection(BaseModel):
    """冻结账号编辑页的原环境、原选择、待切版本及目标预设。"""

    model_config = ConfigDict(extra='forbid')
    expected_generation: StrictInt
    expected_kernel: StrictStr | None
    expected_revision: StrictStr | None
    expected_account_id: StrictInt
    preset: KernelPreset


def _agy_kernel_control(row: dict, action: str, body: dict) -> dict:
    from agy_kernel import kernel_control

    if agy_placement:
        try:
            handled, value = agy_placement.control(row, action, body)
        except (DockerException, RequestException, OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
            if action != 'kernel-apply':
                raise
            # SSH 可能在写入配置之后才丢失回执。此时原许可留到节点写入期限结束。
            raise ConnectionError('所属节点的内核切换回执待核对') from error
        if handled:
            return value
    return kernel_control(account_runtime, row, action, body)


async def _agy_kernel_reconcile_loop() -> None:
    """按服务生命周期推进已保存的内核切换。@return 无。"""
    from agy_kernel_selection import reconcile

    def settle():
        with UPDATE_GATE.admission('agy-kernel'):
            reconcile(account_runtime, agy_placement, _agy_kernel_control)

    while True:
        if account_runtime:
            try:
                await asyncio.to_thread(settle)
            except (OSError, RuntimeError, ValueError, sqlite3.Error):
                # 平台维护或暂时失联时保留待切及原配置。
                pass
        await asyncio.sleep(2)


def _agy_kernel_environment(environment_id: str) -> dict:
    from agy_environment import lookup_environment

    if V3_ENABLED and account_runtime and re.fullmatch(r'[0-9a-f]{32}', environment_id):
        row = lookup_environment(account_runtime, environment_id)
        if row:
            return row
    raise HTTPException(404, '反重力环境不存在')


@app.get('/api/environments/{environment_id}/agy-kernel')
def v3_agy_kernel_catalog(environment_id: str) -> dict:
    """查询目标环境的候选摘要。@param environment_id 固定环境。@return 当前选择及同环境候选。"""
    from agy_kernel import filter_active_catalog
    from agy_kernel_selection import state

    _agy_kernel_environment(environment_id)
    try:
        with account_runtime.environment_lock(environment_id):
            row = _agy_kernel_environment(environment_id)
            catalog = filter_active_catalog(_agy_kernel_control(row, 'kernel-read', {}))
            return {**catalog, 'selection': state(account_runtime, row, catalog.get('current'))}
    except (DockerException, OSError, ValueError, RuntimeError):
        raise HTTPException(409, '当前环境的内核登记需要核对') from None


@app.post('/api/environments/{environment_id}/agy-kernel')
def v3_select_agy_kernel(environment_id: str, body: AgyKernelSelection | AgyKernelPresetSelection) -> dict:
    """切换指定反重力环境的请求内核。@param environment_id 固定环境。@param body 冻结选择。@return 新选择。"""
    from agy_kernel import filter_active_catalog, select_kernel
    from agy_kernel_selection import request, state

    _agy_kernel_environment(environment_id)
    try:
        with UPDATE_GATE.admission('agy-kernel'), account_runtime.environment_lock(environment_id):
            row = _agy_kernel_environment(environment_id)
            if isinstance(body, AgyKernelPresetSelection):
                result = request(account_runtime, row, agy_placement, _agy_kernel_control, body.model_dump())
                if result['selection']['error']:
                    raise ValueError(result['selection']['error'])
                return filter_active_catalog(result)
            if state(account_runtime, row, None)['pending']:
                raise ValueError('反重力账号已有待切内核，请在账号编辑页核对')
            return select_kernel(account_runtime, row, _agy_kernel_control, body.model_dump())
    except (ValueError, RuntimeError) as error:
        raise HTTPException(409, str(error)) from None
    except (DockerException, RequestException, OSError):
        raise HTTPException(503, '内核切换状态待核对，请刷新当前环境') from None


class AgyToolContinuationSelection(BaseModel):
    """绑定已展示环境代次与策略版本的工具续轮设置。"""

    model_config = ConfigDict(extra='forbid')
    expected_generation: StrictInt
    expected_revision: StrictInt
    mode: Literal['claim', 'history', 'claim_with_history']


@app.get('/api/environments/{environment_id}/agy-tool-continuation')
def v3_agy_tool_continuation(environment_id: str) -> dict:
    """读取环境续轮设置。@param environment_id 固定逻辑环境。@return 当前策略和可用性。"""
    from agy_tool_continuation import read_policy

    _agy_kernel_environment(environment_id)
    with account_runtime.environment_lock(environment_id):
        catalog = v3_agy_kernel_catalog(environment_id)
        try:
            policy = read_policy(account_runtime.data, environment_id)
        except (OSError, ValueError):
            raise HTTPException(409, '工具续轮策略需要核对') from None
        return {**policy, 'generation': catalog['generation'],
            'supported': catalog.get('tool_continuation_supported') is True}


@app.post('/api/environments/{environment_id}/agy-tool-continuation')
def v3_select_agy_tool_continuation(environment_id: str, body: AgyToolContinuationSelection) -> dict:
    """保存当前逻辑环境续轮策略。@param environment_id 固定逻辑环境。@param body 已展示范围和新策略。@return 保存后的策略。"""
    from agy_tool_continuation import save_policy

    _agy_kernel_environment(environment_id)
    try:
        with UPDATE_GATE.admission('agy-tool-continuation'), account_runtime.environment_lock(environment_id):
            observed = v3_agy_tool_continuation(environment_id)
            if observed['generation'] != body.expected_generation:
                raise ValueError('环境代次已变化，请刷新后重试')
            policy = save_policy(account_runtime.data, environment_id, body.expected_revision, body.mode,
                supported=observed['supported'])
            return {**observed, **policy}
    except ValueError as error:
        raise HTTPException(409, str(error)) from None
    except OSError:
        raise HTTPException(503, '工具续轮模式保存失败，请刷新当前环境') from None


@app.post("/api/environments/{environment_id}/maintenance")
def v3_environment_maintenance(environment_id: str, body: dict):
    """空闲维护或对账待确认的重授权，不中断正式运行。

    :param environment_id: 不可变环境 ID
    :param body: 维护操作
    :return: 成功结果；占用或归属异常返回冲突
    """
    if not account_runtime:
        raise HTTPException(404)
    from agy_environment import lookup_environment
    agy = lookup_environment(account_runtime, environment_id)
    if agy:
        try:
            if (type(body.get('expected_generation')) is not int or body['expected_generation'] != agy['generation']
                    or body.get('operation') not in ('stop', 'rebuild', 'reconcile')):
                raise ValueError('AGY维护请求缺少冻结环境代次')
            # 已受理的管理请求或后台恢复沿用原准入，避免平台刚切维护时嵌套申请失败。
            with nullcontext() if UPDATE_GATE.continuing() else UPDATE_GATE.admission('agy-environment-maintenance'):
                if agy_placement:
                    with account_runtime.environment_lock(environment_id):
                        handled, _ = agy_placement.control(agy, body['operation'], body)
                        if handled:
                            return {'ok':True}
                account_runtime.maintenance(environment_id, body.get('operation',''), body.get('expected_generation'))
            return {'ok':True}
        except (ValueError,RuntimeError,OSError):
            raise HTTPException(409,'AGY环境有活动请求或需要对账') from None
    connection = get_db()
    try:
        environment = connection.execute("SELECT COALESCE(a.name,e.name) AS name,e.account_id FROM account_environments e "
            "LEFT JOIN accounts a ON a.id=e.account_id WHERE e.environment_id=? AND e.state<>'retired'", (environment_id,)).fetchone()
    finally:
        connection.close()
    if not environment:
        raise HTTPException(404, "环境不存在")
    try:
        # 对账会镜像已提交凭据，必须与提交/绑定共用 owner → profile → environment 锁顺序。
        with _oauth_owner_lock(environment["name"]):
            ownership = credential_ownership.state(environment['account_id']) if credential_ownership and environment['account_id'] else None
            if (body.get('operation') == 'reconcile' and ownership and ownership['phase'] != 'ready'
                    and ownership['input']['direction'] != 'reauth'):
                credential_ownership.resume(credential_ownership._account(environment['account_id']))
                return {'ok': True}
            if body.get('operation') == 'cancel-credential-return' and credential_ownership:
                credential_ownership.cancel_return(credential_ownership._account(environment['account_id']))
                return {'ok': True}
            with _profile_lock(environment["name"]):
                row=_managed_environment(environment_id)
                remote=_remote_environment_result(row,'environment-maintenance',body)
                if remote is None:
                    account_runtime.maintenance(environment_id, body.get("operation", ""), body.get('expected_generation'))
        # 该方法自行领取 owner 锁；不可在上面的非重入锁内调用。
        if body.get("operation") == "reconcile" and login_manager and remote is None:
            login_manager.cleanup_reconciled(environment_id)
        if body.get('operation') == 'reconcile' and credential_ownership and environment['account_id']:
            with _oauth_owner_lock(environment['name']):
                credential_ownership.close_reauth(environment['account_id'])
    except (ValueError, RuntimeError) as exc:
        if body.get("operation") == "reprofile":
            raise HTTPException(409, str(exc)) from None
        raise HTTPException(409, "环境有活动请求、归属冲突或需进一步对账")
    except ConnectionError:
        raise HTTPException(503, "对账结果尚未确认，请稍后重试") from None
    return {"ok": True}


# ---------- 静态 WebUI ----------
class NoStoreStaticFiles(StaticFiles):
    """为 WebUI 静态文件统一附加禁用缓存响应头。"""

    async def get_response(self, path: str, scope) -> Response:
        """
        返回静态文件响应，并阻止浏览器复用旧前端资源。

        :param path: StaticFiles 解析到的相对路径
        :param scope: ASGI 请求上下文
        :return: 带 no-store 响应头的静态文件响应
        """
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
        return response


if WEBUI_DIR.exists():
    app.mount("/", NoStoreStaticFiles(directory=str(WEBUI_DIR), html=True), name="ui")
