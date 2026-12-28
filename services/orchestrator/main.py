"""
vibecoding bench · Orchestrator

职责：
  1. 账号 / 题库 / 任务 / 运行 的 CRUD（SQLite 持久化）
  2. 调度：每账号信号量 = 2，超出排队；任务指定账号派发
  3. 起 sidecar（透明代理 + MITM）→ 起 worker（claude code）→ 等结果 → 清理
  4. 静态托管 WebUI / SSE 推送状态
"""
from __future__ import annotations

import sys as _sys
from main_runtime_bridge import register_main_module as _register_main_module
_register_main_module(_sys.modules[__name__])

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
    os.environ.get("CLAUDE_CODE_VERSION") or "2.1.354",
    "CLAUDE_CODE_VERSION",
) or "2.1.354"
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

# ---------- 核心服务与调度子模块显式导出 ----------
from main_cc2api import (Cc2ApiClient, cc2api_client, _read_bench_profile_identity, _account_proxy_url, _sync_cc2api_credentials_to_profile, _sync_cc2api_credentials_to_profile_locked, _resolve_and_sync_cc2api_credentials, _write_json_atomically, _cc2api_account_is_active_oauth, _cc2api_account_summary, _validate_cc2api_identity, _find_cc2api_account_for_profile, _sync_bound_account_credentials_locked, _sync_bound_account_credentials, _cc2api_error_is_permanent, _claude_exec_env, _host_bench_data_path, _resolve_capture_flows_dirs, _db_lock, get_db, init_db, load_seed_topics, _seed_topics_if_empty, list_topic_rows, _account_reference_counts, _account_is_available, _get_available_account, _login_save_pending, _restore_deleted_account, _infer_deleted_account_id, get_runtime_model_setting, effective_runtime_model, save_runtime_model_setting, get_runtime_effort_setting, effective_runtime_effort, save_runtime_effort_setting, get_runtime_claude_code_version_setting, effective_claude_code_version, _resolve_account_cli_version, _account_cli_settings, _resolve_run_claude_code_version)
from main_prompts_and_quota import (_ensure_run_claude_code_version, _resolve_run_claude_effort_level, _ensure_run_claude_effort_level, save_runtime_claude_code_version_setting, TopicPromptMode, CapturePermissionMode, _CAPTURE_PERMISSION_MODES, _resolve_capture_permission_mode, _NATURAL_TOPIC_PROMPT_CANDIDATE_COUNT, _NATURAL_TOPIC_PROMPT_HISTORY_LIMIT, _NATURAL_TOPIC_PROMPT_NGRAM_SIZE, _NATURAL_TOPIC_PROMPT_STYLE_KEYWORDS, _NATURAL_TOPIC_PROMPT_STYLE_OPENERS, _NATURAL_TOPIC_PROMPT_REQUIREMENTS, _NATURAL_TOPIC_PROMPT_DELIVERIES, _NATURAL_TOPIC_PROMPT_REPORTS, _NATURAL_TOPIC_PROMPT_LAYOUTS, _topic_prompt_values, _topic_prompt_style, _build_natural_topic_prompt_candidates, _normalize_topic_prompt_fingerprint, _topic_prompt_ngrams, _topic_prompt_fingerprint, _topic_prompt_similarity, _select_low_similarity_topic_prompt, _load_recent_topic_prompt_fingerprints, build_topic_prompt, _resolve_topic_prompt, _topic_followup_candidates, _should_load_topic_prompt_history, normalize_claude_model_override, _usage_window, _scoped_weekly_usage_window, _usage_window_with_scoped_fallback, _format_quota_result, _quota_account_error, _TZ_POOL, _ACCOUNT_TIMEZONES, _LANG_POOL, _MEM_POOL, derive_fingerprint, _normalize_account_timezone, _effective_account_timezone, _account_run_window, _window_message, _wait_sidecar_ready, _quota_identity, _write_quota_json)
from main_quota import (QuotaGuard)
from main_runner import (_execution_workload, _public_quota, _public_quota_policy, _quota_source, _quota_control, _read_quota_control, Runner, _ACC_NAME_RE)
from main_sessions import (LoginSession, ContinueSession, LoginManager, ContinueManager)
from main_schedulers import (_oauth_refresh_error_summary, _record_oauth_refresh_attempt, OAuthRefreshScheduler, _find_latest_claude_session_id, _aggregate_claude_session_usage, Scheduler, WarmupScheduler)
from main_routes_projects import (_project_review_refresh, _refresh_project_review_owner, _project_admission, _project_review_admission, _remote_cli_admission, _project_execution_settings, _project_schedule_admission, _project_execution_control, runner, scheduler, login_manager, continue_manager, oauth_refresh_scheduler, warmup_scheduler, quota_guard, account_runtime, cluster_service, cluster_terminal_sessions, cluster_runner, cluster_logins, cluster_bound_logins, cluster_draft_logins, cluster_continues, migration_operations, agy_migrations, agy_placement, credential_ownership, project_iterations, project_iteration_error, project_requester_settings, projects_service, warmup_pi_service, pi_owners, _warmup_engine_taken_over, _projects_account, _pi_admission, _projects_admission, _warmup_projects_admission, _engineering_pi_admission, _merge_native_quota, _projects_native_quota, _warmup_projects_native_quota, _engineering_native_quota, _projects_quota_context, _projects_quota_release, _projects_credentials, _remote_projects_quota_admit, _remote_execution_quota_admit_locked, _complete_remote_run_recovery, _complete_remote_continue_recovery, lifespan, ProjectIterationBatchIn, _project_manager, project_catalog, project_catalog_entry, create_project_iteration_batch, list_project_iteration_batches, get_project_iteration_batch, _transition_project_batch, start_project_iteration_batch, pause_project_iteration_batch, stop_project_iteration_batch, get_project_instance, get_project_instance_usage, get_project_attempt_artifacts, get_project_scenario_attempts, get_project_scenario_artifacts, get_project_scenario_file, project_iterations_stream, get_project_attempt_file)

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

# ---------- 业务路由子模块显式导出与注册 ----------
from main_routes_accounts import (AccountIn, AccountCliSettingsIn, get_account_cli_settings, update_account_cli_settings, RunWindowIntervalIn, RunWindowConfigIn, get_account_run_window, update_account_run_window, WarmupConfigIn, WarmupProjectsResumeIn, _oauth_owner_transition_blocker, _remote_login_admission, _save_remote_login_authorization, _save_remote_draft_profile, _record_remote_draft_authorization, _save_remote_bound_login_authorization, _require_oauth_owner_transition_idle, _account_owner_transition, _sync_owner_credentials, _runtime_owner_transition, _require_cc2api_binding_available, _guard_remote_draft_name, create_account, _create_account_locked, task_proxy_activity, TaskProxySelectionIn, get_task_proxy_selection, put_task_proxy_selection, account_node_assignment, agy_node_assignments, agy_node_assignment, _node_migration_guard, set_initial_account_node, account_work_coordinator, gateway_work_coordinator, _account_work_coordinator_lock, _account_work_activity, _stop_account_work, _settle_account_environment, _account_work_controller, AccountWorkIn, account_work_status, change_account_work, gateway_account_work, gateway_account_recover_refresh, list_accounts, list_cc2api_accounts, _v3_cli_identity, _v3_matched_cli_identity, _prepare_initial_remote_owner, _v3_cli_identity_readonly, sync_account_to_cc2api, Cc2apiBindingIn, create_account_in_cc2api, bind_account_to_cc2api, update_account_process, _cc2api_creation_payload, _associate_account_to_cc2api, update_account_warmup, run_account_warmup_now, resume_account_warmup, delete_account_cc2api_binding, delete_account, _delete_account, query_account_quota)
from main_routes_login import (LoginStartIn, LoginDraftActionIn, LoginCodeIn, _login_drafts, _draft_session, _login_response, _unverified_login_draft, _remote_login_draft_summary, _sync_remote_draft_marker, _mark_remote_draft_node_prepare, _remote_login_draft_action, list_login_drafts, _require_login_draft, reconcile_login_draft, resume_login_draft, restart_login_draft, delete_login_draft, login_start, _send_login_code, login_code, login_code_receipt, login_status, _login_status_snapshot, _remote_login_ws, login_ws, login_commit, _login_commit_locked, login_cancel)
from main_routes_runs import (TopicIn, list_topics, create_topic, update_topic, delete_topic, TaskIn, BatchIn, CaptureRunIn, create_task, list_tasks, delete_task, create_task_batch, list_task_batches, delete_task_batch, pause_task_batch, resume_task_batch, start_capture_run, run_task, runtime_summary, list_runs, _public_followup_progress, _public_run_node, get_run, get_transcript, list_workspace, preview_run_file, get_stats, get_capture, stop_run, _stop_project_run, _request_run_stop, _reconcile_stopping_run, _request_run_stop_locked, delete_run, continue_run_start, continue_run_ws, continue_run_cancel, _require_visible_run, stream_runs, _v3_websocket_authorized)
from main_routes_environments import (_agy_auth_manager, _agy_auth_manager_lock, _resume_account_deletions, _agy_account_hostname, _get_agy_auth_manager, _agy_auth_cleanup_loop, _AGY_AUTH_ROUTE_SAFE_ERRORS, _log_agy_auth_warning, v3_agy_auth, v3_session_grant, v3_session_verify, v3_terminal_ticket, v3_proxy_references, v3_node_proxies, v3_proxy_sync, v3_quiesce, AgyCapacityIn, v3_agy_capacity, v3_native_capture, AgyIngressIn, v3_agy_ingress, prepare_agy_environment_deletion, finish_agy_environment_deletion, v3_agy_environment, _transport_install_blocked, v3_transport, _v3_environment_summary, v3_environments, refresh_v3_physical_features, ContentCaptureOperation, _content_capture_account, v3_request_native_preparation, v3_content_capture, v3_set_content_capture, v3_native_kernel_releases, CriuOperation, v3_criu, v3_set_criu, CpuResourceOperation, _remote_environment_result, _managed_environment, v3_cpu_resources, v3_set_cpu_resources, v3_native_kernel, AgyKernelSelection, AgyKernelPresetSelection, _agy_kernel_control, _agy_kernel_reconcile_loop, _agy_kernel_environment, v3_agy_kernel_catalog, v3_select_agy_kernel, AgyToolContinuationSelection, v3_agy_tool_continuation, v3_select_agy_tool_continuation, v3_environment_maintenance)
from main_routes_projects import register_routes as _register_main_routes_projects
from main_routes_accounts import register_routes as _register_main_routes_accounts
from main_routes_login import register_routes as _register_main_routes_login
from main_routes_runs import register_routes as _register_main_routes_runs
from main_routes_environments import register_routes as _register_main_routes_environments

_register_main_routes_projects(app)
_register_main_routes_accounts(app)
_register_main_routes_login(app)
_register_main_routes_runs(app)
_register_main_routes_environments(app)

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
