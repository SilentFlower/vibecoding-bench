"""把同一 sender 内的官方交互会话绑定到一次次受权的客户端工具往返。"""

from base64 import b64decode
from collections import Counter, deque
from contextlib import ExitStack, suppress
from dataclasses import dataclass, field, replace
import fcntl
from functools import partial
import gzip
from hashlib import sha256
from io import BytesIO
from itertools import chain
from math import isfinite
import hmac
from http.client import IncompleteRead
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
from pathlib import Path
import secrets
import select
import shutil
from sqlite3 import Error as SQLiteError
import struct
from subprocess import TimeoutExpired
import sys
from tempfile import TemporaryDirectory
import termios
import time
from threading import Condition, Event, Thread
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from runtime_files import atomic_text
from tui_cache_policy import model_body
from tui_capacity import (
    TUI_PROCESS_MEMORY, TuiCapacity, TuiCapacityError, TuiProcessRoom, tui_configured_processes, tui_process_override,
)
from tui_cold_history import (
    ColdHistory, MCP_PREFIX, MCP_SERVER, RESUME_PROMPT, SIGNED_THINKING_TYPES, equivalent_auto_tool_choices, tool_result_has_cache_marker,
    current_cache_markers, direct_input_rejection, native_dialogue, native_provider_cache_incompatible, paired_provider_messages,
    repair_native_provider_messages, sanitize_native_provider_messages, terminal_dialogue, tool_result_has_images,
    tool_result_has_text_blocks, tool_result_is_empty, append_subagent_reminder,
)
from tui_direct import DirectModel, DirectRejected, STARTUP_READS, _cli_peer, _frame
from tui_pty_progress import PtyThinkingScreen
from tui_reconnect import ReceiptCheckpoints, digest
from tui_input_policy import (
    CONTEXT_BETA, NATIVE_PROVIDER_FIELDS, SYSTEM_CLEAR_AT_BETA, SYSTEM_EFFORT_BETA, InputRejection,
    ToolHistoryChangeDetail,
    custom_tool_type, direct_model_options, legacy_custom_tool_lists, native_inline_tools, native_input,
    native_system_text, native_tool_addition_tool,
)
from tui_messages import (
    BODY_LIMIT,
    MessageInputObservation,
    MODEL_PROTOCOL_HEADERS,
    ModelResponseError,
    OUTBOUND_BODY_LIMIT,
    SubagentAmbiguousError,
    SubagentBindingError,
    SubagentCapacityError,
    WireStep,
    _blocks,
    _canonicalize_json,
    encode,
    history_and_prefix_digest,
    history_digest,
    input_message,
    prompt_text,
    receipt_snapshot,
    provider_session,
    split_reply,
    tool_receipts,
    valid_model_header_value,
    wire_events,
)
from tui_stream_diagnostics import StreamDiagnostics
from tui_websearch import WebSearch, search_events
from tui_workspace_launch import WorkspaceLaunchObservation, _owned_dir, _owned_file, read_bound_history

# 回执有效期与网关的 BINDING_TTL_MS 一致。进程驻留另行计时。
_RECEIPT_SECONDS = 60 * 60
_PARK_SECONDS = 5 * 60
_PRESSURE_PARK_SECONDS = 60
# CC 2.1.293 的单次 Mod HTTP 调用在 30 秒中止，留出响应和调度余量。
_RECEIPT_POLL_SECONDS = 20
# 与 Magpie 的原生就绪及初始化消费分层一致，只约束启动握手。
_STARTUP_READY_SECONDS = 45
_STARTUP_INITIALIZATION_SECONDS = 65
_STREAM_HEARTBEAT_AFTER_SECONDS = 60
_STREAM_HEARTBEAT_INTERVAL_SECONDS = 15
_STREAM_PING_INTERVAL_SECONDS = 60
_STREAM_QUIET_SECONDS = 30 * 60
# 与 Magpie 的进程容量等待一致。客户端断开和原请求截止仍优先。
_AGENT_CAPACITY_WAIT_SECONDS = 120
# 默认网关预算也是 120 秒，给私有帧转成公开 503 留出回传时间。
_AGENT_CAPACITY_REPLY_SECONDS = 1
# 只在原工具有效期内留历史配对，耗尽时不再发放后台认领权限。
_BACKGROUND_AGENT_LIMIT = 1024
# 与网关保留的服务端会话命名空间一致，对外自报不能打开子代理私有工作区。
AGENT_SESSION_PREFIX = "gateway-tools-"
COMPACT_SESSION_PREFIX = AGENT_SESSION_PREFIX + "compact-"
TITLE_SESSION_PREFIX = AGENT_SESSION_PREFIX + "title-"
SUGGESTION_SESSION_PREFIX = AGENT_SESSION_PREFIX + "suggestion-"
# 官方 CLI 自带的 claude.ai 发布与设计同步工具。sender 持有账号凭据却不服务这些页面，
# 不论网关是否放行客户端同名工具，CLI 自己的这一份都不进入模型工具清单。
SENDER_BLOCKED_TOOLS = ("Artifact", "ArtifactComments", "ArtifactData", "ArtifactCheck", "DesignSync")


@dataclass
class _AgentOffer:
    """记录父工具允许启动的一个子代理。原进程退出后保留有期限的身份和摘要。"""

    parent: "_Actor | None"
    group: object
    tool_digest: bytes
    prompt: bytes
    until: float
    foreground_requested: bool = False
    claimed: str | None = None
    submitted: bool = False
    receipt_received: bool = False
    background_id: str | None = None
    conflicted: bool = False
    messages: Counter = field(default_factory=Counter)
    confirmed_messages: Counter = field(default_factory=Counter)
    submitted_messages: Counter | None = None
    parent_identity: tuple | None = None
    parked_revision: str | None = None

    def waiting_ancestors(self):
        """枚举因本次同步依赖驻留的进程。@return 尚未收到回执的父链。"""
        offer = self
        while (
            offer
            and offer.parent
            and not offer.receipt_received
            and not offer.parent.retired.is_set()
        ):
            yield offer.parent
            offer = offer.parent.agent_offer


@dataclass(frozen=True)
class _ParkedAgents:
    """保存原父轮退场后的派工证明。@param revision 原工具修订。
    @param offers 尚待回执的 Agent 派工。@param directed 同组的定向消息工具。
    """

    revision: str
    offers: dict[str, _AgentOffer]
    directed: tuple[dict, ...]


@dataclass(eq=False)
class _Waiting:
    """将等待中的进程身份与它已认领的父工具绑定，供准入与取消共用。"""

    actor_key: tuple
    offer: _AgentOffer | None = None
    # 已安装的宿主用此字段区分辅助查询与真正的子代理派工。
    agent_summary: bool = False
    classifier: bool = False
    search_query: str | None = None
    recovering: bool = False
    fork: bool = False
    fork_origin: tuple[tuple, str] | None = None
    replaces_receipt: bool = False
    exact_receipt_only: bool = False
    foreground: tuple[tuple, _AgentOffer] | None = None
    groups: frozenset | None = None
    pressure_reclaim_secs: int = _PRESSURE_PARK_SECONDS


def _background_agent_id(receipt):
    # 只识别固定 CLI 的成功启动回执；普通 Agent 输出也可能提到 agentId。
    if receipt.get("is_error", False) is not False:
        return None
    content = receipt.get("content")
    prefix = "Async agent launched successfully."
    if isinstance(content, list):
        if not content or any(
            not isinstance(block, dict)
            or block.get("type") != "text"
            or not isinstance(block.get("text"), str)
            for block in content
        ):
            return None
        # 原版 CLI 可以在启动回执后附其他文本；第二份启动声明使同一个工具的身份有歧义。
        if any(block["text"].startswith(prefix) for block in content[1:]):
            return None
        content = content[0]["text"]
    if not isinstance(content, str):
        return None
    heading, _, rest = content.partition("\n")
    if heading.split(" (", 1)[0] != prefix:
        return None
    line = rest.partition("\n")[0]
    agent_id, marker, _ = line.removeprefix("agentId: ").partition(" (internal ID")
    # 容器入口按网关相同的 256 字节边界接收 agent hint。
    if (
        line.startswith("agentId: ")
        and marker
        and len(agent_id) <= 256
        and agent_id.isascii()
        and agent_id.isalnum()
    ):
        return agent_id
    return None


def _completed_children(messages):
    # 通知里的结果正文可能引用另一条通知。只取最新用户轮顶层通知信封内的任务和派工 ID。
    children = {}
    for row in reversed(messages):
        if row["role"] == "assistant":
            break
        for block in _blocks(row):
            if block["type"] != "text":
                continue
            text = block["text"].strip().removeprefix("<system-reminder>").strip()
            text = text.removeprefix("[SYSTEM NOTIFICATION - NOT USER INPUT]").strip()
            if not text.startswith("<task-notification>"):
                continue
            header = text.partition("<summary>")[0].partition("<result>")[0]
            match = re.match(r"<task-notification>\s*<task-id>([^<>]{1,256})</task-id>\s*"
                             r"<tool-use-id>([^<>]{1,256})</tool-use-id>", header)
            if match and "<status>completed</status>" in header and "</task-notification>" in text:
                children[match[1]] = sha256(match[2].encode()).digest()
    return children


def _agent_prompt(messages):
    # 子代理的首条用户消息原样承载 Agent.prompt。只允许明确文本块与 CLI 提醒块。
    for row in messages:
        if row["role"] == "system":
            continue
        if row["role"] != "user":
            break
        content = row["content"]
        if isinstance(content, str) and content:
            return content, Counter()
        if isinstance(content, list) and all(
            block["type"] == "text" and isinstance(block.get("text"), str)
            for block in content
        ):
            texts = [block["text"] for block in content]
            # 优先保留完整字符串。仅有一个业务文本时才忽略独立的原生上下文提醒。
            if len(texts) > 1:
                texts = [
                    text
                    for text in texts
                    if not (
                        text.startswith("<system-reminder>\n")
                        and text.rstrip().endswith("</system-reminder>")
                    )
                ]
            if texts and texts[0]:
                extras = Counter()
                prefix = "The coordinator sent a message while you were working:\n"
                suffix = "\n\nAddress this before completing your current task."
                for text in texts[1:]:
                    if not text.startswith(prefix) or not text.endswith(suffix):
                        raise SubagentBindingError("追加消息缺少原生定向投递标记")
                    extras[sha256(text[len(prefix):-len(suffix)].encode()).digest()] += 1
                return texts[0], extras
        break
    raise SubagentBindingError("子代理首轮缺少可核对的输入")


def _json(data):
    return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _install_mod(source, private_dir):
    # copytree(source, private_dir) 会把发行目录的 0755 覆到已核验的会话根目录。
    # 各子目录只来自镜像固定清单，外层 0700 权限始终由账号工作区持有。
    for component in (".claude-plugin", "hooks"):
        shutil.copytree(source / component, private_dir / component, dirs_exist_ok=True)


@dataclass(frozen=True)
class _ModelSubmission:
    """一次已认领的模型步骤。正文、账号凭据和头仅在账号服务内持有。"""

    step: WireStep
    handle: "_Reserved"
    body: bytes = field(repr=False)
    headers: dict = field(repr=False)
    account_token: str | None = field(repr=False)

    def record_cli_handoff(self):
        """原生适配器确认交付后，向本次调试采集交回实际正文与协议选项。@return 无。"""
        capture = getattr(self.handle, "capture", None)
        if capture is not None:
            capture.append((list(self.headers.items()), self.body))


class _StaleReceipt(ValueError):
    """迟到或重复的私有查询，只结束本次查询。"""


# 仅映射内部静态 ValueError 文案至固定 ASCII 枚举，避免日志泄露任何业务正文或参数。
_CALLBACK_FAILURE_REASONS = {
    "直发签名块缺少原生证明": "signed_block_invalid",
    "思考增量与原版签名块不一致": "thinking_signature_mismatch",
    "原生直发终态后收到新的分片": "chunk_after_stop",
    "原生直发分片索引无效": "chunk_index_invalid",
    "原生工具索引重复": "duplicate_tool_index",
    "原版模型返回了未声明的客户端工具": "undeclared_direct_tool",
    "未知直发增量": "unknown_direct_chunk",
    "公开文本增量与官方步骤结果不符": "answer_digest_mismatch",
    "模型流报告错误或在终态后继续": "wire_error_or_after_stop",
    "模型内容块索引无效": "wire_block_index_invalid",
    "模型流缺少首帧": "wire_missing_message_start",
    "模型内容块无效": "wire_block_invalid",
    "模型工具不属于本轮声明": "wire_undeclared_tool",
    "工具参数超过可续轮的正文上限": "wire_tool_args_too_large",
    "模型工具输入必须是对象": "wire_tool_input_not_object",
    "工具终态缺少原工具组": "wire_tool_stop_without_tools",
    "模型流的边界或顺序无效": "wire_sequence_invalid",
}


def _callback_failure_reason(error):
    """提取回调异常对应的脱敏固定原因码。

    @param error 捕获到的回调异常对象。
    @return 命中白名单时返回固定原因枚举，否则返回 None。
    """
    return _CALLBACK_FAILURE_REASONS.get(str(error)) if isinstance(error, ValueError) else None


class _Callback(BaseHTTPRequestHandler):
    """只在当前会话的回环端口接收原版 Mod 回执。"""

    def log_message(self, *_):
        """省略可能包含客户数据的访问日志。@return 无。"""

    def do_CONNECT(self):
        """将已许可的直发转交同一账号代理。@return 无。"""
        direct = self.server.actor.direct
        if direct is None:
            self.send_error(403)
        else:
            direct.connect(self)

    def do_GET(self):
        """声明 MCP 使用单次 JSON 应答。@return 无。"""
        if self.path in STARTUP_READS and self.server.actor.direct is not None:
            self.server.actor.direct.policy(self)
            return
        self.send_error(405)

    def do_POST(self):
        """按会话令牌校验并分发结构化事件。@return 无。"""
        target = urlsplit(self.path)
        if target.scheme or target.netloc:
            self.send_error(403)
            return
        actor = self.server.actor
        mcp = target.path == "/mcp" and actor.cold_history is not None
        model = target.path == actor.model_path + "/v1/messages"
        bearer = actor.model_authorization() if model else actor.bearer
        if target.path.startswith('/direct/'):
            bearer = actor.direct.bearer if actor.direct is not None else None
        if model and (actor.driver.managed_oauth or actor.direct is not None
                      or os.environ.get("V3_DEPLOYMENT_ID") == "us"):
            bearer = None
        if target.path.startswith('/transport/'):
            direct = actor.direct
            bearer = direct.transport_bearer if direct and _cli_peer(actor.process, self) else None
        otlp = target.path == "/v1/logs"
        if otlp:
            direct = actor.direct
            bearer = direct.otlp_bearer if direct and direct.otlp_bearer and _cli_peer(actor.process, self) else None
        authorization = self.headers.get("Authorization", "")
        if bearer is None or not authorization.isascii() or not hmac.compare_digest(
            authorization, "Bearer " + bearer
        ):
            self.send_error(403)
            return
        if otlp:
            # 遥测日志仅为辅助观测通道，单次异常绝不中止业务会话。
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= BODY_LIMIT:
                    raise ValueError("遥测载荷长度无效")
                raw = self.rfile.read(length)
                encoding = self.headers.get("Content-Encoding", "identity").lower()
                if encoding == "gzip":
                    with gzip.GzipFile(fileobj=BytesIO(raw)) as stream:
                        raw = stream.read(BODY_LIMIT + 1)
                if encoding not in ("identity", "gzip") or len(raw) > BODY_LIMIT:
                    raise ValueError("遥测载荷编码无效")
                reply = actor.direct.observe_otlp_logs(json.loads(raw))
                payload = _json(reply).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            except (ValueError, TypeError, KeyError, OSError):
                self.close_connection = True
                with suppress(OSError):
                    self.send_error(400)
            return
        try:
            limit = OUTBOUND_BODY_LIMIT if model else BODY_LIMIT
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= limit:
                raise ValueError("回调正文长度无效")
            raw = self.rfile.read(length)
            encoding = self.headers.get("Content-Encoding", "identity").lower()
            if encoding == "gzip":
                with gzip.GzipFile(fileobj=BytesIO(raw)) as stream:
                    raw = stream.read(limit + 1)
            if encoding not in ("identity", "gzip") or len(raw) > limit:
                raise ValueError("回调正文编码无效")
            data = json.loads(raw)
            if model:
                actor.serve_model(self, data, native_raw=raw)
                return
            reply = actor.cold_history.mcp(data) if mcp else actor.callback(self.path, data)
            if reply is None:
                self.send_response(202)
                self.end_headers()
                return
            fragmented = target.path in ("/begin", "/results", "/prompt")
            payload = actor.chunk_reply(reply, encoded=True) if fragmented else _json(reply).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            if mcp and data.get("method") == "tools/list":
                actor.mcp_ready.set()
        except (_StaleReceipt, DirectRejected):
            with suppress(OSError):
                self.send_error(409)
        except ModelResponseError as error:
            actor.abort(error)
            with suppress(OSError):
                self.send_response(error.status)
                self.send_header("Content-Type", "application/json")
                if error.retry_after is not None:
                    self.send_header("Retry-After", str(error.retry_after))
                self.send_header("Content-Length", str(len(error.body)))
                self.end_headers()
                self.wfile.write(error.body)
        except (ValueError, TypeError, KeyError, OSError, RuntimeError) as error:
            stage = target.path if target.path in (
                "/begin", "/results", "/end", "/complete", "/failed", "/reply",
                "/transport/offer", "/transport/status",
                "/direct/permit", "/direct/response", "/direct/extra-body", "/direct/reply",
                "/direct-chunk", "/direct-signed", "/repair-history",
            ) else "callback"
            actor.abort(error, stage=stage, reason=_callback_failure_reason(error))
            self.close_connection = True
            if not getattr(self, "model_stream_started", False):
                with suppress(OSError):
                    self.send_error(409)


class _StreamKeepalive:
    """维护已确认上游 SSE 的业务静默和公开保活时钟。"""

    def __init__(self, now):
        self.eligible_at = now + _STREAM_HEARTBEAT_AFTER_SECONDS
        self.next_at = self.eligible_at
        self.quiet_until = now + _STREAM_QUIET_SECONDS
        self.ping_at = self.eligible_at
        self.message_started = False

    def observe(self, batch, now):
        """按即将交付的业务帧更新时间。@param batch 原生分帧。@param now 单调时间。@return 无。"""
        # 直发投影以 event 首行区分帧。大工具参数只检查前缀，保活不续业务静默期限。
        if any(frame.startswith(b"event: ") and not frame.startswith(b"event: ping\n") for frame in batch):
            self.quiet_until = now + _STREAM_QUIET_SECONDS
            self.next_at = max(self.eligible_at, now + _STREAM_HEARTBEAT_INTERVAL_SECONDS)
        if any(frame.startswith(b"event: message_start\n") for frame in batch):
            self.message_started = True

    def wait(self, now):
        """计算最近的保活或静默期限。@param now 单调时间。@return 剩余秒数。"""
        return max(0, min(self.next_at, self.quiet_until) - now)

    def frame(self, now):
        """生成不参与工具回执的 SSE 保活。@param now 单调时间。@return 保活帧或静默到期。"""
        if now >= self.quiet_until:
            return None
        self.next_at = now + _STREAM_HEARTBEAT_INTERVAL_SECONDS
        if self.message_started and now >= self.ping_at:
            self.ping_at = now + _STREAM_PING_INTERVAL_SECONDS
            return _frame({"type": "ping"})
        return b": flower2api keepalive\n\n"


class _Actor:
    """维护一个真实交互子进程与它的已登记会话。"""

    def __init__(
        self, driver, identity, reservation, settings, prompt, slot, agent_offer=None
    ):
        self.driver = driver
        self.slot = slot
        self.room_lease = None
        self.receipt_lookups = 0
        self.identity = identity
        self.reservation = reservation
        self.cli_version = reservation.get("cli_version", getattr(driver, "cli_version", None))
        self.agent_offer = agent_offer
        self.agent_messages = Counter()
        self.prior_agent_messages = None
        self.agent_offers = {}
        self.completed_normally = False
        self.settings = settings
        self.direct = DirectModel(self) if getattr(driver, 'direct_mode', False) else None
        self.prompt = prompt
        self.prompt_hash = sha256(prompt.encode()).digest()
        self.marker = "Flower session " + uuid4().hex
        self.media_paths: tuple[str, ...] = ()
        self.media_numbers: list[str] = []
        self.media_screen = b""
        self.bearer = secrets.token_urlsafe(32)
        self.model_bearer = secrets.token_urlsafe(32)
        self.model_path = "/model/" + self.model_bearer if driver.managed_oauth else ""
        self.launch_token = None
        self.oauth_file = False
        self.credential_dir = None
        self.classifier = False
        self.transient_workspace = None
        self.guard_text = "Flower2API 会话 " + uuid4().hex
        self.changed = Condition()
        self.ready = Event()
        self.mcp_ready = Event()
        self.startup_complete = Event()
        self.startup_until = None
        self.startup_failure_paths = ()
        self.dead = Event()
        self.retired = Event()
        self.failure = None
        self.stream_timed_out = False
        self.master = None
        self.process = None
        self.upstream_session_id = None
        self.launch_observation = WorkspaceLaunchObservation()
        self.step = None
        self.frame_batch = []
        self.finished = False
        self.history = None
        self.opening_history = None
        self.expected = None
        self.receipt_revision = None
        self.continuation_retry = None
        self.recovery_attempt = None
        self.control_path = None
        self.control_id = None
        self.control_failure_paths = ()
        self.startup_trace_path = None
        self.startup_trace_mtime = None
        self.startup_traces_seen = {}
        self.handed_back = False
        self.parked_at = None
        self.wait_until = None
        self.park_failed = False
        self.answers = {}
        self.delivered = set()
        self.receipt_key = secrets.token_bytes(32)
        self.claim = None
        self.port = None
        self.worker = None
        self.cold_history = None
        self.web_search = None
        self.recovery_history = None
        self.fork_session = None
        self.fork_borrowed_slot = False
        self.fork_origin = None
        self.replaces_receipt = False
        self.fork_results = {}
        self.signed_tool_models = {}
        self.outgoing_replies = {}

    def model_authorization(self):
        """读取当前模型回环的账号授权。@return 当前回合 AT 或原会话口令。"""
        with self.changed:
            if self.oauth_file:
                return self.claim.account_token if self.claim is not None else None
            return self.launch_token if self.model_path else self.model_bearer

    def abort(self, failure=None, *, stage="process", reason=None):
        """保存首个受控错误并唤醒等待者。@param failure 原始异常。@param stage 内部阶段。
        @param reason 受控原因分类。@return 无。
        """
        with self.changed:
            if self.direct is not None:
                self.direct.cancel_startup_tunnels()
                self.direct.outgoing_replies.clear()
            if self.failure is None and failure is not None:
                if (self.direct is not None and not isinstance(failure, ModelResponseError)
                        and (pending := self.direct.consume_pending_error()) is not None):
                    # 已有待交接或交换中的真实上游 HTTP 400/403 时，优先保留原错误语义而非覆盖为 502/503。
                    failure = pending
                self.stream_timed_out = stage == "stream_wait" and isinstance(failure, TimeoutError)
                if trace := getattr(self.claim, "stream_diagnostics", None):
                    kind = ("timeout" if isinstance(failure, TimeoutError)
                            else "model_response" if isinstance(failure, ModelResponseError)
                            else "io_error" if isinstance(failure, OSError) else "process_error")
                    trace.failure = {"stage": stage, "kind": kind, "reason": reason,
                                     "at_ms": time.time_ns() // 1_000_000}
                if not isinstance(failure, ModelResponseError):
                    before_send = self.step is None or not self.step.claimed
                    print(_json({"event": "tui_session_failure", "stage": stage,
                                 "reservation_id": getattr(self.claim, "reservation", self.reservation).get("reservation_id"),
                                 "exception_type": type(failure).__name__, "before_send": before_send,
                                 **({"reason": reason} if reason else {})}),
                          file=sys.stderr, flush=True)
                    message = "原生会话在模型提交前中断" if before_send else "原生模型响应中断"
                    if before_send:
                        # 原生策略请求现在由 CLI 持有，沿受控首错分类保留原有的可操作提示。
                        message = {
                            "policy_unverified": "官方组织策略尚未验证，请检查账号代理或组织权限",
                            "policy_denied": "团队组织策略禁止插件联网，V2 会话无法启动",
                        }.get(reason, message)
                    failure = ModelResponseError(503 if before_send else 502, _json({"type": "error", "error": {
                        "type": "api_error", "message": message,
                    }}).encode(), source="tui_session_before_model" if before_send else "tui_session_error",
                        before_send=before_send)
                if (self.claim is not None and self.direct is not None and self.direct.http_ok
                        and self.direct.step is self.step):
                    # 回收前保存同一模型响应的旁读或 OTLP 用量事实，JSON 投影可能尚未形成首帧。
                    self.claim.partial_usage = self.direct.opening_usage() or self.direct.otlp_usage() or {}
                self.failure = failure
            self.dead.set()
            with suppress(OSError):
                self._publish_control()
            self.changed.notify_all()

    def _publish_control(self):
        """发布当前预留的私有等待归属。@return 无。"""
        if self.control_path is None:
            return
        reservation = getattr(self.claim, "reservation", self.reservation)
        deadline = reservation["deadline_unix_ms"]
        if not self.startup_complete.is_set():
            deadline = min(deadline, int((time.time() + _STARTUP_READY_SECONDS) * 1000))
        atomic_text(self.control_path, _json({"id": self.control_id,
            "reservation_id": reservation.get("reservation_id"), "deadline_unix_ms": deadline,
            "cancelled": self.dead.is_set() or self.claim is None,
            **({"stream_diagnostics": True} if getattr(self.claim, "stream_diagnostics", None) else {})}))

    def _observe_control_failure(self):
        """读取属于当前预留的独立失败通知。@return 无。"""
        for stage, path in self.control_failure_paths:
            try:
                with ExitStack() as stack:
                    directory = _owned_dir(stack, path.parent)
                    with _owned_file(directory, path.name) as source:
                        record = json.load(source)
                if record.get("id") != self.control_id or self.control_id is None:
                    continue
                message = record.get("error", "")
                if not isinstance(message, str):
                    continue
                reason = "hook_error"
                if "Couldn't verify your organization's policy" in message:
                    reason = "policy_unverified"
                elif "disabled by your organization's policy" in message or "policy disallows" in message:
                    reason = "policy_denied"
                with self.changed:
                    # 进程正常退场时回调会收到原等待结束，已保存的工具组继续沿冷续读取。
                    if not (self.completed_normally and self.dead.is_set()):
                        original = self.direct.consume_pending_error() if self.direct is not None else None
                        self.abort(original or RuntimeError("原生控制钩子失败"), stage=stage, reason=reason)
                return
            except (OSError, ValueError, AttributeError, TypeError):
                continue

    def _observe_startup_trace(self):
        """投影官方读取的脱敏阶段，省略原始错误及请求正文。@return 无。"""
        if self.startup_trace_path is None:
            return
        try:
            modified = self.startup_trace_path.stat().st_mtime_ns
            if modified == self.startup_trace_mtime:
                return
            with ExitStack() as stack:
                directory = _owned_dir(stack, self.startup_trace_path.parent)
                with _owned_file(directory, self.startup_trace_path.name) as source:
                    records = json.load(source)
            self.startup_trace_mtime = modified
            for path, value in records.items():
                if path not in STARTUP_READS or not isinstance(value, dict) or value.get("id") != self.control_id:
                    continue
                phases = ('request', 'permit', 'permit_ok', 'permit_denied', 'connect', 'connect_ok',
                          'connect_denied', 'response', 'error')
                if value.get("stage") not in phases:
                    continue
                stamp = (value.get("started_at"), value.get("at"), value.get("stage"))
                if self.startup_traces_seen.get(path) == stamp:
                    continue
                self.startup_traces_seen[path] = stamp
                fields = {"stage":value["stage"],
                          "reservation_id":getattr(self.claim, "reservation", self.reservation).get("reservation_id")}
                for key in ("status", "permit_status", "connect_status"):
                    if type(value.get(key)) is int and 100 <= value[key] <= 599:
                        fields[key] = value[key]
                if type(value.get("failed")) is bool:
                    fields["failed"] = value["failed"]
                if type(value.get("duration_ms")) in (int, float) and isfinite(value["duration_ms"]) and value["duration_ms"] >= 0:
                    fields["duration_ms"] = value["duration_ms"]
                if isinstance(value.get("timings_ms"), dict):
                    fields["timings_ms"] = {key: elapsed for key, elapsed in value["timings_ms"].items()
                        if key in phases and type(elapsed) in (int, float) and isfinite(elapsed) and elapsed >= 0}
                if "error_code" in value:
                    known = ('ECONNRESET', 'ECONNREFUSED', 'ETIMEDOUT', 'EPIPE', 'ENOTFOUND', 'EAI_AGAIN',
                             'ENETUNREACH', 'EHOSTUNREACH', 'ERR_STREAM_DESTROYED', 'ERR_TLS_CERT_ALTNAME_INVALID',
                             'CERT_HAS_EXPIRED', 'DEPTH_ZERO_SELF_SIGNED_CERT', 'UNABLE_TO_VERIFY_LEAF_SIGNATURE', 'local_error')
                    fields["error_code"] = value["error_code"] if value["error_code"] in known else "unknown"
                print(_json({"event":"tui_startup_https", "path":path, "account_id":self.identity[0],
                             "environment_id":self.identity[1], "generation":self.identity[2], **fields}),
                      file=sys.stderr, flush=True)
        except (OSError, ValueError, AttributeError, TypeError, OverflowError):
            pass

    def chunk_reply(self, reply, *, encoded=False):
        """分段交付大回执。@param reply 原始回复。@param encoded 是否直接交付已编码的 HTTP 载荷。
        @return 原回复或首段；encoded 为真时返回对应 JSON 字节。
        """
        text = _json(reply)
        if len(text) <= 256 * 1024:
            return text.encode() if encoded else reply
        with self.changed:
            ticket = uuid4().hex
            self.outgoing_replies[ticket] = text
            result = {"reply": ticket, "part": text[:256 * 1024], "next": 256 * 1024}
            return _json(result).encode() if encoded else result

    def start(self, command):
        """由专属监护线程创建 PTY、Mod 与原版子进程。@param command 已认领的启动指令。@return 无。"""
        self.startup_until = time.monotonic() + min(
            _STARTUP_INITIALIZATION_SECONDS,
            max(0, self.reservation["deadline_unix_ms"] / 1000 - time.time()),
        )
        self.worker = Thread(target=self._monitor, args=(command,), daemon=True)
        try:
            self.worker.start()
        except BaseException:
            # 未启动的线程没有 finally 来归还名额，交由预留的 close 同步收回。
            self.worker = None
            self.abort()
            raise

    def _stage_current_images(self, home, resources):
        sources = [block["source"] for block in self.cold_history.current_blocks if block["type"] == "image"]
        if not sources:
            return None
        # 原生文件粘贴会附带来源。使用本进程内的目录别名，模型不会收到账号私有目录路径。
        folder = Path(resources.enter_context(TemporaryDirectory(prefix="images-", dir=home / "tmp")))
        descriptor = os.open(folder, os.O_PATH | os.O_DIRECTORY)
        resources.callback(os.close, descriptor)
        aliases = []
        for index, source in enumerate(sources, 1):
            name = f"attachment-{index}.{source['media_type'].split('/')[1]}"
            with os.fdopen(os.open(folder / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
                stream.write(b64decode(source["data"], validate=True))
            aliases.append(f"/proc/self/fd/{descriptor}/{name}")
        self.media_paths = tuple(aliases)
        return descriptor

    def _terminal_marker(self):
        return "".join(f"[Image #{number}] " for number in self.media_numbers) + self.marker

    def _observe_image_paste(self, data):
        """读取本次粘贴实际渲染的编号，保留跨块标记。@param data 新 PTY 字节。@return 已显示新附件。"""
        screen = self.media_screen + data
        matches = list(re.finditer(rb"\[Image(?:[ \t]|\x1b\[[0-?]*[ -/]*[@-~])*#([0-9]+)\]", screen))
        numbers = [match[1].decode("ascii") for match in matches if match[1].decode("ascii") not in self.media_numbers]
        if numbers:
            # 恢复历史和多图重绘可能带出旧标记。当前输入中的新附件位于最后，编号由原 CLI 决定。
            self.media_numbers.append(numbers[-1])
            self.media_screen = b""
            return True
        remainder = screen[matches[-1].end():] if matches else screen
        start = remainder.rfind(b"[Image")
        self.media_screen = remainder[start:] if start >= 0 else remainder[-5:]
        return False

    def _observe_startup_failure(self):
        # 只读取本次启动前已清理的私有文件，原始文案留在会话内，公开诊断使用固定分类。
        failures = []
        for stage, path in self.startup_failure_paths:
            try:
                with ExitStack() as stack:
                    directory = _owned_dir(stack, path.parent)
                    with _owned_file(directory, path.name) as source:
                        record = json.load(source)
                failures.append((record["at"], stage, record["error"]))
            except (OSError, ValueError, KeyError, TypeError):
                continue
        if not failures:
            return
        _, stage, message = min(failures)
        reason = "hook_error"
        for fragment, category in (
            ("Couldn't verify your organization's policy", "policy_unverified"),
            ("policy disallows", "policy_denied"),
            ("disabled by your organization's policy", "policy_denied"),
            ("ECONNRESET", "connection_reset"), ("ECONNREFUSED", "connection_refused"),
            ("timed out", "timeout"), ("返回 HTTP", "http_status"),
        ):
            if fragment in message:
                reason = category
                break
        self.abort(RuntimeError("原生启动钩子失败"), stage=stage, reason=reason)

    def _monitor(self, command):
        master, slave = None, None
        try:
            home, mod = self.driver.launcher.session_paths(command)
            self.control_path = home / ".claude/flower-control.json"
            self.startup_trace_path = home / ".claude/flower-startup-https.json"
            self.control_failure_paths = tuple((stage, home / ".claude" / name) for stage, name in (
                ("control_session", "flower-session-error.json"),
                ("control_direct", "flower-direct-error.json"),
            ))
            for _, path in self.control_failure_paths:
                path.unlink(missing_ok=True)
            self._publish_control()
            self.startup_failure_paths = tuple((stage, home / ".claude" / name) for stage, name in (
                ("startup_session", "flower-session-start-error.json"),
                ("startup_direct", "flower-direct-start-error.json"),
            ))
            for _, path in self.startup_failure_paths:
                path.unlink(missing_ok=True)
            server = ThreadingHTTPServer(("127.0.0.1", 0), _Callback)
            with server, ExitStack() as history_resources:
                server.actor = self
                self.port = server.server_address[1]
                endpoint = "http://127.0.0.1:" + str(self.port)
                version = Path(__file__).resolve().with_name("tui-mod")
                # 原版进程只能读取自己的 mod 根目录。启动前只复制镜像内的固定程序。
                plugin = mod
                _install_mod(version, plugin)
                direct_binding = home / '.claude/flower-direct.json'
                try:
                    (plugin / "hooks/binding.js").write_text(
                        f"export const endpoint = {_json(endpoint)}\nexport const bearer = {_json(self.bearer)}\n"
                        f"export const direct = {_json(self.direct is not None)}\n"
                        f"export const startupFailurePath = {_json(str(self.startup_failure_paths[0][1]))}\n"
                        f"export const controlPath = {_json(str(self.control_path))}\n"
                        f"export const failurePath = {_json(str(self.control_failure_paths[0][1]))}\n"
                        f"export const startupTracePath = {_json(str(home / '.claude/flower-startup-https.json'))}\n"
                    )
                    if self.direct is not None:
                        self.direct.opening_path = home / ".claude/flower-agent-opening.json"
                        atomic_text(direct_binding, _json({'endpoint': endpoint, 'bearer': self.direct.bearer,
                                                          'authorize_turn': bool(self.direct.transport_bearer),
                                                          'manage_env': not self.direct.uses_preload,
                                                          'controlPath': str(self.control_path),
                                                          'failurePath': str(self.control_failure_paths[1][1]),
                                                          'startupTracePath': str(home / '.claude/flower-startup-https.json')}))
                    # 第二层拒绝用于 Mod 未能截获工具的情况，客户端从不触达服务器工具。
                    classic = {
                        # Artifact 系列在 2.1.293 默认开启，flagSettings 层的关闭优先于其它设置来源。
                        "enableArtifact": False,
                        # 上下文压缩完全由外层客户端控制；内层受管 CLI 严禁因默认压缩窗口（如 2.1.354 opus-5-6 的 400k）擅自自动压缩触发 503。
                        "autoCompactEnabled": False,
                        # DesignSync 没有独立开关。整名拒绝会把 CLI 自带工具移出清单，客户端工具经 MCP 前缀或
                        # 直发正文提供，不受这条规则影响。
                        "permissions": {"deny": list(SENDER_BLOCKED_TOOLS)},
                        "hooks": {
                            "PreToolUse": [
                                {
                                    "hooks": [
                                        {
                                            "type": "command",
                                            "command": 'printf \'%s\\n\' \'{"hookSpecificOutput":{"hookEventName":"PreToolUse",'
                                            '"permissionDecision":"deny","permissionDecisionReason":"工具由客户端执行"}}\'',
                                        }
                                    ]
                                }
                            ]
                        }
                    }
                    if self.web_search is not None:
                        # 工具名单和两层权限钩子都只在这个搜索进程开放 WebSearch。
                        classic["hooks"]["PreToolUse"][0]["matcher"] = "^(?!WebSearch$).+$"
                    plan = self.cold_history
                    launch_plan = self.recovery_history or plan
                    if plan is not None and (plan.thinking or {}).get("display") == "summarized":
                        classic["showThinkingSummaries"] = True
                    opts = [
                        # 同一预留会话的显示名稳定。传成单个参数，兼容以连字符开头的合法会话 ID。
                        f"--name={self.reservation['session_id']}",
                        "--model",
                        self.settings["model"],
                        "--strict-mcp-config",
                        "--permission-mode",
                        "dontAsk",
                        "--setting-sources",
                        "",
                        "--disable-slash-commands",
                        "--settings",
                        _json(classic),
                        "--tools",
                        "WebSearch" if self.web_search is not None else "",
                        "--plugin-dir",
                        str(plugin),
                    ]
                    if self.web_search is not None:
                        opts.extend(["--allowedTools", "WebSearch"])
                    launch_options = {}
                    resume = None
                    wait_for_mcp = False
                    if plan is not None:
                        # 本轮设置来自当前账号，恢复时也应按当前轮构造系统正文。
                        opts.extend(["--system-prompt-snapshot", "off"])
                        if system_prompt := plan.system_argument():
                            flag, text = system_prompt
                            instructions = plugin / "instructions.md"
                            atomic_text(instructions, text)
                            opts.extend([flag, str(instructions)])
                        if plan.effort:
                            opts.extend(["--effort", plan.effort])
                        if plan.tools and not plan.native_cc:
                            wait_for_mcp = True
                            mcp = plugin / "mcp.json"
                            atomic_text(mcp, _json({"mcpServers": {MCP_SERVER: {
                                "type": "http", "url": endpoint + "/mcp", "headers": {
                                    "Authorization": "Bearer " + self.bearer,
                                },
                            }}}))
                            opts.extend(["--mcp-config", str(mcp)])
                        launch_options["prepare_history"] = partial(
                            launch_plan.import_session, fixed_session=self.upstream_session_id is not None,
                        )
                        if self.recovery_history is None:
                            launch_options["prepare_history"] = partial(
                                launch_plan.import_session, replay_resources=history_resources,
                                observation=self.launch_observation,
                                fixed_session=self.upstream_session_id is not None,
                            )
                            if (media := self._stage_current_images(home, history_resources)) is not None:
                                launch_options["media_fd"] = media
                        if self.direct is not None:
                            launch_options["prepare_history"] = partial(self.direct.bind_transcript,
                                                                        launch_options["prepare_history"])
                        resume = bool(launch_plan.history)
                    elif self.receipt_revision is not None:
                        launch_options["recover_incomplete_history"] = True
                    master, slave = os.openpty()
                    self.master = master
                    # 纯图文提交先显示附件标记。让当前编号留在固定 CLI 的提示行可视范围内。
                    columns = min(0xffff, max(100, len(self.marker) + sum(
                        len(f"[Image #{index}] ") for index in range(1, len(self.media_paths) + 1)) + 4))
                    fcntl.ioctl(
                        slave, termios.TIOCSWINSZ, struct.pack("HHHH", 32, columns, 0, 0)
                    )
                    pty_screen = (
                        PtyThinkingScreen(rows=32, cols=columns)
                        if self.direct is not None and not self.direct.uses_preload and self.web_search is None
                        else None
                    )
                    pty_generation = self.direct.pty_thinking_generation if pty_screen is not None else 0
                    if self.dead.is_set():
                        raise RuntimeError("原预留已经取消")
                    budget = self.settings.get("max_tokens")
                    env = (
                        {"CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(budget)}
                        if type(budget) is int and budget > 0
                        else {}
                    )
                    thinking = self.settings.get("thinking", {})
                    if thinking.get("type") == "disabled":
                        env["MAX_THINKING_TOKENS"] = "0"
                    elif (plan is not None and thinking.get("type") == "enabled"
                          and type(thinking.get("budget_tokens")) is int and thinking["budget_tokens"] > 0):
                        env["CLAUDE_CODE_DISABLE_ADAPTIVE_THINKING"] = "1"
                        env["MAX_THINKING_TOKENS"] = str(thinking["budget_tokens"])
                    if launch_plan is not None:
                        if launch_plan.explicit_cache():
                            # 已声明的断点直接随历史或工具传递，停用自动布点以保留位置及 TTL 顺序。
                            env["DISABLE_PROMPT_CACHING"] = "1"
                        if launch_plan.cache_ttl != "off":
                            # 每个外部子代理有自己的 CLI 主步骤，也从本轮预留读取缓存时长。
                            env["CLAUDE_CODE_PROMPT_CACHE_TTL"] = launch_plan.cache_ttl
                    if self.direct is not None and self.direct.transport_bearer:
                        launch_options['transport_bearer'] = self.direct.transport_bearer
                    if self.direct is not None and self.direct.otlp_bearer:
                        launch_options['otlp_bearer'] = self.direct.otlp_bearer
                    self.process = self.driver.launcher.launch_session(
                        self.reservation,
                        command,
                        arguments=opts,
                        config_dir=home / ".claude",
                        environment=env,
                        resume=resume,
                        terminal_fd=slave,
                        mod_dir=plugin,
                        model_endpoint=(endpoint + self.model_path, self.launch_token or self.model_bearer),
                        observation=self.launch_observation,
                        **({"oauth_file": True} if self.oauth_file else {}),
                        **launch_options,
                    )
                    if self.direct is not None:
                        self.driver.last_started_cli = self.cli_version
                    os.close(slave)
                    slave = None
                    callback = Thread(
                        target=server.serve_forever,
                        kwargs={"poll_interval": 0.05},
                        daemon=True,
                    )
                    callback.start()
                    try:
                        ready_until = time.monotonic() + _STARTUP_READY_SECONDS
                        seen, tail, submitted = False, b"", False
                        media_index, waiting_for_image = 0, False
                        while not self.dead.is_set() and self.process.poll() is None:
                            self._observe_startup_trace()
                            self._observe_control_failure()
                            if self.dead.is_set():
                                break
                            if not self.startup_complete.is_set():
                                self._observe_startup_failure()
                                if self.dead.is_set():
                                    break
                                if time.monotonic() >= ready_until:
                                    self.abort(TimeoutError("原生会话启动就绪超时"), stage="startup_ready")
                                    break
                            elif self.direct is not None:
                                with self.changed:
                                    if (self.direct.recoverable_tool(self.step, interrupted=True)
                                            and not (self.direct.projection is not None
                                                     and self.direct.projection.tools_delivered
                                                     and self.direct.projection.handle.stream)):
                                        # 两版 CLI 共用旁读事实，已结束的工具流无需等待下一次模型事件。
                                        self.abort(RuntimeError("上游工具流在交付前中断"), stage="tool_stream")
                                        break
                            with self.changed:
                                if self.claim and self.claim.disconnected and self.claim.disconnected.is_set():
                                    # 网关已释放这次私有发送。空闲模型也随监护循环退出。
                                    break
                                if self._retire_expired_receipt():
                                    break
                            if select.select([master], [], [], 0.1)[0]:
                                # 在 os.read 前读取代际快照，防止读取旧步骤残余字节期间并发切代导致旧值借新代际混入。
                                generation = self.direct.pty_thinking_generation if pty_screen is not None else 0
                                data = os.read(master, 65536)
                                if not data:
                                    break
                                if pty_screen is not None:
                                    try:
                                        if generation != pty_generation:
                                            pty_screen.reset_for_step()
                                            pty_generation = generation
                                        parsed_tokens = pty_screen.feed(data)
                                        if parsed_tokens is not None:
                                            self.direct.observe_pty_thinking_tokens(
                                                parsed_tokens, generation=generation
                                            )
                                    except Exception as exc:
                                        # 旁路思考进度解析严格 fail-open，记录脱敏异常类型后停用旁路解析，绝不中断主会话。
                                        print(_json({
                                            "event": "tui_pty_thinking_disabled",
                                            "exception_type": type(exc).__name__,
                                        }), file=sys.stderr, flush=True)
                                        pty_screen = None
                                screen = tail + data
                                seen |= "❯".encode() in screen
                                if waiting_for_image and self._observe_image_paste(data):
                                    waiting_for_image = False
                                tail = screen[-4:]
                            initialized = (seen
                                and self.ready.is_set()
                                and (self.direct is None or self.direct.started.is_set())
                                and (not wait_for_mcp or self.mcp_ready.is_set())
                            )
                            if initialized and not self.startup_complete.is_set():
                                if self.direct is not None:
                                    # 启动完成后先收回全部启动期保活 CONNECT 隧道，确保进入模型阶段前零残留连接。
                                    self.direct.close_startup_tunnels(max(0.0, ready_until - time.monotonic()))
                                with self.changed:
                                    self.startup_complete.set()
                                    self._publish_control()
                                    self.changed.notify_all()
                            if (
                                initialized and not submitted
                                and not self.dead.is_set()
                                and not waiting_for_image
                            ):
                                if media_index:
                                    os.write(master, b" ")
                                if media_index < len(self.media_paths):
                                    path = self.media_paths[media_index].encode()
                                    os.write(master, b"\x1b[200~" + path + b"\x1b[201~")
                                    media_index += 1
                                    # CLI 用光标定位显示标记中的空格。等实际渲染出编号再贴下一张。
                                    waiting_for_image = True
                                    self.media_screen = b""
                                    tail = b""
                                    continue
                                # 客户正文交给 Mod。PTY 只接收服务端生成的标记和附件别名。
                                os.write(master, self.marker.encode())
                                if not self.dead.wait(0.18):
                                    os.write(master, b"\r")
                                submitted = True
                    except Exception as error:
                        # 先保存真正的监护错误，再唤醒等待者，避免清理先被误记成 process_exit。
                        self.abort(error, stage="process")
                        raise
                    finally:
                        self._observe_startup_trace()
                        self._observe_control_failure()
                        if not self.startup_complete.is_set():
                            self._observe_startup_failure()
                        if not self.dead.is_set() and self.process.poll() is not None:
                            self.abort(RuntimeError("原生交互进程退出"), stage="process_exit")
                        self.abort()
                        server.shutdown()
                        callback.join()
                finally:
                    if self.process is not None:
                        self.process.terminate()
                        try:
                            self.process.wait(timeout=1)
                        except TimeoutExpired:
                            self.process.kill()
                            self.process.wait()
                    (plugin / "hooks/binding.js").unlink(missing_ok=True)
                    (home / ".claude/flower-signature-error.json").unlink(missing_ok=True)
                    (home / ".claude/flower-model-error.json").unlink(missing_ok=True)
                    if self.direct is not None:
                        direct_binding.unlink(missing_ok=True)
                    for _, path in self.startup_failure_paths:
                        path.unlink(missing_ok=True)
                    for _, path in self.control_failure_paths:
                        path.unlink(missing_ok=True)
                    self.control_path.unlink(missing_ok=True)
                    self.control_path = None
                    if self.cold_history is not None:
                        (plugin / "mcp.json").unlink(missing_ok=True)
                        (plugin / "instructions.md").unlink(missing_ok=True)
        except Exception as error:
            # 任何启动、归属或终端错误都会由等待中的发送者以中断报告；不记录客户正文。
            self.abort(error, stage="process")
        finally:
            for fd in (master, slave):
                if fd is not None:
                    os.close(fd)
            self.abort()
            self.driver._retire(self)

    def callback(self, path, data):
        """按回合次序接受 Mod 事件并施加背压。@param path 回调类型。@param data 官方事件。@return 回执。"""
        if self.direct is not None:
            if path == '/direct/ready':
                self.direct.started.set()
                return {}
            if path == '/direct/turn':
                return self.direct.authorize_turn(data)
            if path.startswith('/transport/'):
                return self.direct.transport(path, data)
            if path in ('/direct/permit', '/direct/response') and self.direct.transport_bearer:
                raise DirectRejected('293 的传输回执必须来自原进程')
            if path == '/direct/permit':
                return self.direct.permit(data)
            if path == '/direct/response':
                return self.direct.response(data)
            if path == '/direct/extra-body':
                return self.direct.extra_body(data)
            if path == '/direct/reply':
                return self.direct.reply(data)
            if path in ('/direct-chunk', '/direct-signed'):
                return self.direct.observe(data, signed=path == '/direct-signed')
            if path == '/repair-history':
                return self.direct.recovery(data)
            if path == '/end':
                if self.direct.retry_history is not None:
                    return {'repair': True}
                if self.direct.pending_error is not None:
                    return self.direct.resolve_pending_error(data)
                data = self.direct.close_response(data)
        with self.changed:
            if self.dead.is_set():
                raise ValueError("进程已取消")
            if path == "/reply":
                text = self.outgoing_replies[data["reply"]]
                offset = data["offset"]
                if type(offset) is not int or not 0 <= offset < len(text):
                    raise ValueError("原回调分段位置无效")
                end = min(len(text), offset + 256 * 1024)
                if end == len(text):
                    del self.outgoing_replies[data["reply"]]
                return {"part": text[offset:end], "next": end if end < len(text) else None}
            if path == "/ready":
                self.ready.set()
            elif (
                path == "/prompt"
                and self.prompt is not None
                and len(self.media_numbers) == len(self.media_paths)
                and data.get("marker") == self._terminal_marker()
            ):
                prompt, self.prompt = self.prompt, None
                if self.web_search is not None:
                    return {"webSearch": self.direct.begin_web_search()}
                if self.cold_history is not None and self.cold_history.current_blocks and self.recovery_history is None:
                    blocks = self.cold_history.submitted_blocks()
                    if self.media_paths:
                        # 内容块中的图像由实际 PTY 粘贴提供。回调只描述它们在图文中的位置。
                        blocks = [{"type": "image"} if block["type"] == "image" else block for block in blocks]
                    return {"prompt": data["marker"], "guard": self.guard_text, "blocks": blocks,
                            "media": bool(self.media_paths)}
                return {"prompt": prompt, "guard": self.guard_text}
            elif path == "/web-search-result" and self.web_search is not None:
                self._finish_web_search(data)
            elif path == "/results":
                return self._tool_results(data)
            elif path == "/failed" and self.direct is not None:
                original = self.direct.consume_pending_error()
                self.abort(original or RuntimeError("原生模型步骤失败"), stage=path)
            elif path == "/begin":
                if self.step is None or self.claim is None or self.dead.is_set():
                    raise ValueError("缺少已提交的有效预留")
                if self.direct is not None and self.step.terminal_seen:
                    raise DirectRejected('本次直发已经收口')
                if set(self.answers) != self.delivered:
                    raise ValueError("原工具尚未接到全部回执")
                if (
                    self.step.native is not None
                    or not isinstance(data.get("turn"), str)
                    or type(data.get("step")) is not int
                ):
                    raise ValueError("原生步骤已认领或缺少原始步骤标识")
                self.step.native = (data["turn"], data["step"])
                self.step.native_model = data.get("model")
                self.expected = None
                self.wait_until = None
                if self.claim.direct_options and (self.direct is None or self.direct.uses_preload):
                    return {"modelOptions": self.claim.direct_options, "modelBetas": self.claim.model_betas}
            elif path == "/end":
                if (
                    self.step is None
                    or self.step.native != (data.get("turn"), data.get("step"))
                    or self.finished
                    or not self.step.stopped
                ):
                    raise ValueError("原版 CLI 未确认相同模型响应的终态")
                native_reason = data.get("reason")
                # 原版 CLI 对空内容拒答可能省略结束原因。仅在同一步的原模型流已确认拒答时接受该确认。
                if self.step.reason != native_reason and not (
                    native_reason is None and self.step.reason == "refusal" and not self.step.blocks
                ):
                    raise ValueError("原版 CLI 未确认相同模型响应的终态")
                if (
                    not self.changed.wait_for(
                        lambda: self.dead.is_set() or self.step.final is not None, 120
                    )
                    or self.dead.is_set()
                ):
                    raise ValueError("模型响应未完整结束")
                self.step.terminal_seen = True
                if trace := getattr(self.claim, "stream_diagnostics", None):
                    trace.end_accepted_at_ms = time.time_ns() // 1_000_000
                # 拒答或命中生成上限时，CLI 可能继续下一步。已核对的原响应应在当前步骤交付。
                if self.step.reason in ("tool_use", "refusal") or self.direct is not None and self.step.reason in (
                    "max_tokens", "stop_sequence", "model_context_window_exceeded"
                ):
                    self._finish_step()
            elif path == "/complete" and self.step is not None:
                if (
                    not self.step.terminal_seen
                    or self.step.native[0] != data.get("turn")
                    or data.get("aborted") is not False
                    or self.step.reason == "tool_use"
                ):
                    raise ValueError("原版 TUI 未正常结束本个会话轮次")
                # /end 提前交付后，迟到的 /complete 只确认归属，避免再次排入已结束的响应队列。
                if not self.finished:
                    self._finish_step()
            else:
                raise ValueError("非法原生步骤状态")
        return {}

    def _finish_web_search(self, data):
        step, _ = self.direct.current_web_search()
        if self.direct.pending_error is not None:
            # 独立搜索收到上游 400/403 时优先按同 request_id 短等 OTLP 补齐策略/分类证据，避免退化 502。
            if (pending := self.direct.resolve_web_search_error()) is not None:
                self.abort(pending)
                return
        usage, observed = self.direct.web_search_evidence()
        try:
            if (data.get("failed") is True or not step.claimed or not self.direct.http_ok
                    or (self.direct.uses_preload and observed is None)):
                raise ValueError("缺少原版 WebSearch 的真实模型回应")
            blocks, count = self.web_search.blocks(data.get("receipt"), observed)
        except ValueError:
            self.abort(ModelResponseError(502, b"", source="local_provider_event"))
            return
        if usage is None and not self.direct.uses_preload:
            # 无 preload 版本优先通过同 request_id 的本地 OTLP api_request 获取精确 6 项 token 计量。
            usage = self.direct.otlp_usage(wait_seconds=0.35)
        if usage is None:
            if self.direct.uses_preload:
                usage = {"input_tokens": 0, "output_tokens": 0}
            elif self.claim is not None:
                # 仅 OTLP 意外缺席或上游无 request-id 时回退未知用量占位，由网关记为未知而非 0 token。
                self.claim.opening_usage_placeholder = True
        wire = []
        for event in search_events(step.native_model, blocks, count, usage):
            step.observe(event)
            wire.append(_frame(event))
        step.final = wire
        step.terminal_seen = True
        self._finish_step()

    def _tool_results(self, data):
        """在持有 actor 条件锁时等待本步工具。@param data 私有查询。@return 原始回执或下次查询编号。"""
        ids = data.get("ids")
        if (not isinstance(ids, list) or not ids or self.step is None
                or not all(isinstance(i, str) for i in ids) or len(set(ids)) != len(ids)):
            raise _StaleReceipt("原生工具归属无效")
        requested = set(ids)
        declared = {b["id"] for b in (self.expected or self.step.blocks) if b["type"] == "tool_use"}
        delivered = self.delivered
        if not requested <= declared or requested & delivered:
            raise _StaleReceipt("原生工具未在该轮登记或已经交付")
        # 编号绑定此 actor 的模型步骤及工具子集；轮询次数不会增加驻留记录。
        ticket = hmac.new(self.receipt_key, _json(sorted(ids)).encode(), sha256).hexdigest()
        if "ticket" in data and data["ticket"] != ticket:
            raise _StaleReceipt("工具等待编号已失效")
        timeout = _RECEIPT_POLL_SECONDS
        if self.wait_until is not None and self.claim is None:
            if self._retire_expired_receipt():
                raise _StaleReceipt("原进程已结束等待")
            remaining = self.wait_until - time.monotonic()
            if remaining > 0:
                timeout = min(timeout, remaining)
        if not self.changed.wait_for(
            lambda: self.dead.is_set() or delivered is not self.delivered or requested <= self.answers.keys(),
            timeout,
        ):
            if self._retire_expired_receipt():
                raise _StaleReceipt("原进程已结束等待")
            return {"pending": ticket}
        if self.dead.is_set() or delivered is not self.delivered or requested & delivered:
            raise _StaleReceipt("原生工具回执已取消、已交付或已换轮")
        delivered.update(requested)
        return {"results": [self.answers[i] for i in ids]}

    def _observe(self, step, event):
        with self.changed:
            if self.dead.is_set():
                raise RuntimeError("原工具步骤已退出")
            started = (event and event.get("type") == "content_block_start"
                       and isinstance(event.get("content_block"), dict)
                       and event["content_block"].get("type") in ("tool_use", "server_tool_use"))
            if started:
                # 在发布首帧前让旧版和升级排空沿用原保护。单次例外只能在进程退场后登记。
                self.driver.checkpoints.new_tool(self.identity, self.receipt_revision)
            protected = step.protect_tool_replay
            try:
                block = step.observe(event)
            except (ValueError, TypeError, KeyError, AttributeError):
                step.protect_tool_replay = True
                raise
            if self.direct is not None and block is not None and block["type"] == "tool_use":
                # 直发的正常闭合由公开投影记录执行资格，保留闭合前已触发的防重保护。
                step.protect_tool_replay = protected
        if self.reservation.get("agent_summary"):
            # 进度回复只交给辅助请求，模型输出不能创建业务工具派工。
            return
        if block is None or block["type"] != "tool_use" or block["name"] not in ("Agent", "Task", "SendMessage"):
            if step.stopped:
                with self.driver.lock:
                    self.driver.lock.notify_all()
            return
        # 在公开关闭帧之前发布完整工具；等待方和提交方都按 driver → actor 顺序获取锁。
        with self.driver.lock, self.changed:
            arguments = block.get("input")
            if not isinstance(arguments, dict):
                return
            if block["name"] in ("Agent", "Task"):
                prompt = arguments.get("prompt")
                if isinstance(prompt, str) and prompt:
                    self.agent_offers[block["id"]] = _AgentOffer(
                        self, step.offer_group, sha256(block["id"].encode()).digest(), sha256(prompt.encode()).digest(),
                        time.monotonic() + _RECEIPT_SECONDS,
                        foreground_requested=arguments.get("run_in_background") is False,
                    )
            elif block["name"] == "SendMessage":
                self.driver._record_message(self, arguments)
            self.driver.lock.notify_all()

    def _direct_interruption(self, step):
        """核对已退场直发响应的失败证据。@param step 原模型步骤。@return 工具中断及文本步骤失败。"""
        direct = self.direct
        response_opened = step is direct.step and direct.http_ok and bool(direct.request_id)
        proof = direct.tool_progress(step)
        failure = self.failure
        model_error = isinstance(failure, ModelResponseError)
        if proof.get("blocked") is True or model_error and failure.source == "local_provider_event":
            return False, False
        # 首包前只认明确的 HTTP 失败和等待超时，提交未知的连接中断沿原账本收口。
        transport_failed = self.stream_timed_out or (
            model_error and failure.source == "managed_oauth_http" and failure.status >= 500
        )
        tool_cut = proof.get("blocked") is False and (proof.get("interrupted") is True or transport_failed)
        interrupted = proof.get("recoverable") is True or (
            step.partial_client_tool and (tool_cut or direct.interrupted_tool(step))
        )
        text_cut = (self.recovery_attempt is not None and not step.stopped and not step.tool_ids
                    and (transport_failed or response_opened))
        return interrupted, text_cut

    def _park_receipt(self):
        # 回执先落盘，原进程才能退出。网关的逐组对账依赖这个标记区分冷续和孤立回执。
        ids = sorted(block["id"] for block in self.expected if block["type"] == "tool_use")
        return bool(ids) and self.driver.checkpoints.park(
            self.identity, self.receipt_revision, self.identity[:5], digest(ids),
        )

    def _retire_expired_receipt(self):
        if (self.dead.is_set() or self.wait_until is None or self.claim is not None or self.receipt_lookups
                or time.monotonic() < self.wait_until):
            return False
        return self._retire_waiting_receipt(expired=True)

    def _retire_waiting_receipt(self, *, expired=False):
        if self.finished and self.expected:
            try:
                ready = self._park_receipt() or expired and not self.driver.checkpoints.waiting_revision(
                    self.identity, self.receipt_revision)
            except (OSError, SQLiteError, ValueError):
                ready = False
            if not ready:
                if not self.park_failed:
                    print(_json({"event": "tui_receipt_park_failed"}), file=sys.stderr, flush=True)
                    self.park_failed = True
                return False
            self.completed_normally = True
        self.abort()
        return True

    def _finish_step(self):
        self.expected = self.step.blocks if self.step.reason == "tool_use" else None
        if self.expected:
            plan = self.cold_history
            native = plan.receipt_boundary() if plan is not None and not plan.native_cc else None
            if native is not None:
                if self.step.response_model and any(b["type"] in SIGNED_THINKING_TYPES for b in self.expected):
                    self.signed_tool_models.update(dict.fromkeys(self.step.tool_ids, self.step.response_model))
                if self.signed_tool_models:
                    native["signed_tool_models"] = self.signed_tool_models
            self.receipt_revision = self.driver.checkpoints.offer(
                self.identity, self.reservation["session_id"], self.history,
                [receipt_snapshot(b) for b in self.expected], _RECEIPT_SECONDS,
                native=native, cc_fork_scope=getattr(self.claim, "cc_fork_scope", None),
                cli_version=self.cli_version if self.direct else None,
                agent_scope=(self.identity[:6] if self.reservation.get("agent_hint") else self.identity[:5])
                if plan is not None and not self.reservation.get("agent_summary") and (
                    plan.native_cc or self.driver.direct_mode and self.reservation.get("receipt_fork_session_protocol")) else None,
            )
            tools = {block["name"] for block in self.expected if block["type"] == "tool_use"}
            native = plan is not None and plan.native_cc
            self.handed_back = (native and bool(self.reservation.get("agent_hint")) and tools == {"SubagentHandback"})
            # StructuredOutput 给校验错误留出即时回传窗口。原生子任务交接可凭原组恢复，
            # 即使父通知完全在客户端消化，交付终帧后也无需保留正在等工具的 CLI。
            self.parked_at = time.monotonic()
            self.park_failed = False
            terminal = native and tools == {"StructuredOutput"}
            self.wait_until = self.parked_at + (30 if terminal else _PARK_SECONDS)
            for offer in self.agent_offers.values():
                offer.until = self.parked_at + (30 if terminal else _RECEIPT_SECONDS)
        self._publish(self.step.final)
        self.finished = True
        self.changed.notify_all()

    def _publish(self, batch):
        # 调用方持有同一 Condition；最多缓存一个尚未被公开连接消费的 SSE 事件。
        if (
            not self.changed.wait_for(
                lambda: self.dead.is_set() or not self.frame_batch, 120
            )
            or self.dead.is_set()
        ):
            raise RuntimeError("公开输出已中断")
        self.frame_batch = batch
        self.changed.notify_all()

    def _matches_current_blocks(self, content):
        if not isinstance(content, list):
            return False
        expected = self.cold_history.submitted_blocks()
        if not self.media_paths:
            actual = [block.get("text") if isinstance(block, dict) and block.get("type") == "text" else None
                      for block in content[-len(expected):]]
            return actual == [block["text"] for block in expected]
        sources = [{"type": "text", "text": f"[Image: source: {path}]"} for path in self.media_paths]
        tail = content[-(len(expected) + len(sources)):]
        if any(not isinstance(block, dict) for block in tail):
            return False
        normalized = [{key: value for key, value in block.items() if key != "cache_control"} for block in tail]
        actual = normalized[:len(expected)]
        if normalized[len(expected):] != sources:
            return False
        # 固定 CLI 会在追加来源说明前为最后一个文本块补一个换行。
        if expected[-1]["type"] == "text" and actual[-1] == {**expected[-1], "text": expected[-1]["text"] + "\n"}:
            actual[-1] = expected[-1]
        return actual == expected

    def _claim_model_step(self, step):
        handle = self.claim
        if handle.kind == "recovered" and not self.driver.checkpoints.submit(
            self.identity, self.receipt_revision, handle.request_digest, True,
            attempt_id=handle.reservation.get("reservation_id"),
        ):
            raise InputRejection("recovery_used")
        if self.room_lease is not None:
            self.room_lease.startup_finished()
        step.claimed = True
        self._advance_tool_receipts()

    def _advance_tool_receipts(self):
        """本次模型步骤已获准，给下一组工具分配独立的回执记录和票据。"""
        self.answers = {}
        self.delivered = set()
        self.receipt_key = secrets.token_bytes(32)
        self.changed.notify_all()

    def _main_request(self, body, handle):
        if (
            not isinstance(body, dict)
            or body.get("stream") is not True
            or self.step is None
            or body.get("model") != self.step.native_model
        ):
            return False
        rows = body.get("messages")
        if not isinstance(rows, list) or not rows or not isinstance(rows[-1], dict):
            return False
        native_messages = "messages" in handle.direct_options
        if not native_messages and not isinstance(rows[-1].get("content"), list):
            return False
        if handle.kind == "continuation":
            _, results = split_reply(rows)
            ids = [b.get("tool_use_id") for b in results]
            return (
                bool(ids)
                and set(ids) == self.delivered == set(handle.answers)
                and len(ids) == len(self.delivered)
            )
        if self.recovery_history is not None or self.fork_results or (self.cold_history is not None
                and self.cold_history.native_cc and handle.kind == "recovered"):
            # 恢复会话可能在已闭合的结果后生成额外助理边界。核对完整历史中的原调用 ID 后再查本轮标记。
            expected_ids = set(handle.answers) | self.fork_results.keys()
            ids = [block.get("tool_use_id") for row in rows if isinstance(row.get("content"), list)
                   for block in row["content"] if block.get("type") == "tool_result"
                   and block.get("tool_use_id") in expected_ids]
            if set(ids) != expected_ids or len(ids) != len(expected_ids):
                return False
        if native_messages:
            # PTY 须已消费原提示。出站许可另逐项比较本轮冻结的完整协议消息。
            return self.prompt is None
        # 2.1.293 在新轮或恢复后都只用最近用户输入及紧随的系统行认领本次许可。
        last_user = next(
            (
                i
                for i in range(len(rows) - 1, -1, -1)
                if isinstance(rows[i], dict) and rows[i].get("role") == "user"
            ),
            None,
        )
        if last_user is None:
            return False
        content = rows[last_user].get("content")
        line = "prompt.submit hook additional context: " + self.guard_text
        multiple = self.cold_history is not None and self.cold_history.current_blocks and self.recovery_history is None
        # Mod 失效时 CLI 可能保留标记。只有按顺序保留原图文和已知附件来源才能认领本轮。
        if multiple and not self._matches_current_blocks(content):
            return False
        if isinstance(content, list):
            marker = "<system-reminder>\n" + line + "\n</system-reminder>"
            guard_count = sum(
                1
                for block in content
                if isinstance(block, dict)
                and block.get("type") == "text"
                and block.get("text") in (marker, marker + "\n")
            )
            if guard_count:
                return guard_count == 1
            # 恢复失败轮时 CLI 会合并相邻用户行。本轮提示是合并后的最后一个文本块。
            latest = content[-1] if content else None
            if not isinstance(latest, dict) or latest.get("type") != "text":
                return False
            content = latest.get("text")
        # 合并用户行和原生字符串用户行都要求精确提示和单独的当前系统标记行。
        if not multiple and (
            not isinstance(content, str)
            or sha256(content.encode()).digest() != self.prompt_hash
        ):
            return False
        tail = rows[last_user + 1 :]
        if not tail or any(
            not isinstance(r, dict)
            or r.get("role") != "system"
            or not isinstance(r.get("content"), list)
            for r in tail
        ):
            return False
        return (
            sum(
                block["text"].split("\n").count(line)
                for row in tail
                for block in row["content"]
                if isinstance(block, dict)
                and block.get("type") == "text"
                and isinstance(block.get("text"), str)
            )
            == 1
        )

    @staticmethod
    def _protocol_headers(sdk_headers, handle):
        # 能力由本轮 SDK 实际声明，普通 API 只能选择已具备的 beta。
        options = handle.model_headers
        version = options.get("anthropic-version")
        beta = options.get("anthropic-beta")
        sdk_beta = sdk_headers.get("anthropic-beta", "")
        supported = {token.strip() for token in sdk_beta.split(",")}
        if (version is not None and version != sdk_headers.get("anthropic-version", "2023-06-01")
                or beta is not None and not handle.preserve_model_beta
                and any(token.strip() not in supported for token in beta.split(","))):
            raise ModelResponseError(422, _json({"type": "error", "error": {
                "type": "invalid_request_error", "code": "unsupported_parameter",
                "message": "请求的协议版本或 beta 超出本轮原生 SDK 能力",
            }}).encode(), source="tui_cli_input_guard")
        actual = {}
        for name, value in sdk_headers.items():
            name = name.lower()
            if (name in MODEL_PROTOCOL_HEADERS - {"anthropic-version", "anthropic-beta"}
                    or name.startswith("x-stainless-")) and valid_model_header_value(value):
                actual[name] = value
        for name, value in options.items():
            # 公开 JSON 转成上游 SSE 时，沿用同轮原生请求的接收声明。
            if name != "accept" or handle.stream:
                actual[name] = value
        if not (handle.preserve_model_beta and beta):
            if sdk_beta:
                actual["anthropic-beta"] = sdk_beta
            else:
                actual.pop("anthropic-beta", None)
        return actual

    def _claim_model(self, sdk_headers, native, native_raw=None):
        """在当前预留中认领一次模型提交。@param sdk_headers 该 CLI 的本轮头。
        @param native 内层 CLI 用于配对的请求。@param native_raw CLI 已提交的原始正文。
        @return 本次模型提交的输入，未匹配时为空。
        """
        inferred_thinking = None
        with self.driver.lock, self.changed:
            step, handle = self.step, self.claim
            pending = not (
                self.dead.is_set()
                or step is None
                or handle is None
                or step.native is None
                or step.claimed
                or (self.oauth_file and (
                    not handle.account_token or not hmac.compare_digest(
                        sdk_headers.get("Authorization", ""), "Bearer " + handle.account_token
                    )
                ))
                or not self._main_request(native, handle)
            )
            if pending:
                if self.oauth_file and handle.expires_at <= time.time_ns() // 1_000_000:
                    raise ModelResponseError(503, _json({"type": "error", "error": {
                        "type": "api_error", "message": "V2 账号凭据已过期",
                    }}).encode())
                if (
                    handle.kind == "new"
                    and self.agent_offer is not None
                    and not self.driver._valid_agent(
                        self.agent_offer, self.identity[-1], self.agent_messages
                    )
                ):
                    # sender 已允许启动终端时，父工具仍可能拒绝。提交模型前再核对一次。
                    raise SubagentBindingError("子代理的原工具已拒绝或取消")
                headers = handle.model_headers
                if handle.model_header_policy:
                    headers = self._protocol_headers(sdk_headers, handle)
                if handle.kind == "new" and self.agent_offer is not None:
                    self.agent_offer.messages.clear()
                    self.agent_messages.clear()
                if self.cold_history is not None:
                    thinking = self.cold_history.thinking
                    if thinking is not None and thinking["type"] != "disabled" and (
                        native.get("thinking") != thinking
                        or (thinking["type"] == "enabled" and native.get("max_tokens") != self.cold_history.max_tokens)
                    ):
                        message = ("CLI 未保留请求的自适应思考显示模式" if thinking["type"] == "adaptive"
                                   else "CLI 未保留请求的固定思考预算或输出上限")
                        raise ModelResponseError(422, _json({"error": {"type": "invalid_request_error",
                            "code": "unsupported_parameter", "message": message}}),
                            source="tui_cli_input_guard")
                    context_management = self.cold_history.context_management
                    if context_management is not None and (
                        native.get("context_management") != context_management
                        or CONTEXT_BETA not in {value.strip() for value in sdk_headers.get("anthropic-beta", "").split(",")}
                    ):
                        raise ModelResponseError(422, _json({"error": {"type": "invalid_request_error",
                            "code": "unsupported_parameter", "message": "CLI 未保留请求的历史管理策略"}}),
                            source="tui_cli_input_guard")
                    if self.cold_history.effort is not None:
                        output = native.get("output_config")
                        if not isinstance(output, dict) or output.get("effort") != self.cold_history.effort:
                            raise ModelResponseError(422, _json({"error": {"type": "invalid_request_error",
                                "code": "unsupported_parameter", "message": "CLI 当前模型未生成请求的推理强度"}}),
                                source="tui_cli_input_guard")
                    if not self.cold_history.matches_tool_choice(native):
                        raise ModelResponseError(422, _json({"error": {"type": "invalid_request_error",
                            "code": "unsupported_parameter", "message": "CLI 未保留请求的工具选择"}}),
                            source="tui_cli_input_guard")
                    output_history = self.recovery_history or self.cold_history
                    if self.fork_results and not output_history.matches_imported_receipts(
                        native, self.fork_results.values()
                    ):
                        raise ModelResponseError(422, _json({"error": {"type": "invalid_request_error",
                            "code": "unsupported_parameter", "message": "CLI 未保留分叉的原工具回执"}}),
                            source="tui_cli_input_guard")
                    if not output_history.matches_history_cache_markers(native):
                        raise ModelResponseError(422, _json({"error": {"type": "invalid_request_error",
                            "code": "unsupported_parameter", "message": "CLI 未保留历史缓存标记"}}),
                            source="tui_cli_input_guard")
                    if not output_history.matches_history_tool_images(native):
                        raise ModelResponseError(422, _json({"error": {"type": "invalid_request_error",
                            "code": "unsupported_parameter", "message": "CLI 未保留历史工具结果中的图文"}}),
                            source="tui_cli_input_guard")
                    if not output_history.matches_history_empty_tool_results(native):
                        raise ModelResponseError(422, _json({"error": {"type": "invalid_request_error",
                            "code": "unsupported_parameter", "message": "CLI 未保留空工具结果"}}),
                            source="tui_cli_input_guard")
                    if not output_history.matches_history_tool_text_blocks(native):
                        raise ModelResponseError(422, _json({"error": {"type": "invalid_request_error",
                            "code": "unsupported_parameter", "message": "CLI 未保留工具结果中的原始文本块"}}),
                            source="tui_cli_input_guard")
                    if handle.kind != "continuation" and not output_history.matches_recovered_signatures(native):
                        raise ModelResponseError(422, _json({"error": {"type": "invalid_request_error",
                            "code": "unsupported_parameter", "message": "CLI 未保留已核对的签名工具历史"}}),
                            source="tui_cli_input_guard")
                elif handle.api_context is not None:
                    offered = {v.strip() for v in sdk_headers.get("anthropic-beta", "").split(",")}
                    thinking = handle.thinking if handle.thinking is not None else native.get("thinking", {})
                    clears = any(edit["type"] == "clear_thinking_20251015" for edit in handle.api_context.get("edits", []))
                    # 历史管理的本地能力拒绝发生在消费原工具组的恢复许可之前。
                    if CONTEXT_BETA not in offered or (clears and thinking.get("type") not in ("enabled", "adaptive")):
                        raise ModelResponseError(422, _json({"error": {"type": "invalid_request_error",
                            "code": "unsupported_parameter", "message": "本轮 CLI 不支持请求的历史管理策略"}}),
                            source="tui_cli_input_guard")
                    if clears and handle.thinking is None:
                        inferred_thinking = thinking
                self._claim_model_step(step)
                raw, handle.raw = handle.raw, None
                account_token = handle.account_token
        if not pending:
            return None
        if self.cold_history is not None:
            if native_raw is None:
                raise RuntimeError("冷导入缺少实际 CLI 正文")
            handle.body_source = "interactive_cli"
            plan = self.recovery_history or self.cold_history
            handle.instruction_location = plan.observed_instruction_location(native)
            return _ModelSubmission(step, handle, native_raw, headers, account_token)
        # 旧进程仍校验启动 AT。文件模式的令牌已经与原生步骤绑定。
        if handle.api_context is not None:
            if inferred_thinking is not None:
                # 只有清理思考且客户端省略 thinking 时，复用同一原版步骤实际启用的配置。
                raw = _json({**json.loads(raw), "thinking": inferred_thinking}).encode()
            beta = headers.get("anthropic-beta", "")
            if CONTEXT_BETA not in {v.strip() for v in beta.split(",")}:
                headers = {**headers, "anthropic-beta": ",".join(filter(None, (beta, CONTEXT_BETA)))}
        if handle.system_control_betas:
            # CLI 根据自己的输入生成 beta。兼容正文保留原消息级控制，由发送器补齐对应声明。
            beta = headers.get("anthropic-beta", sdk_headers.get("anthropic-beta", ""))
            offered = {part.strip() for part in beta.split(",")}
            missing = [item for item in handle.system_control_betas if item not in offered]
            if missing:
                headers = {**headers, "anthropic-beta": ",".join(filter(None, (beta, *missing)))}
        raw, headers = provider_session(
            raw, headers, self.identity[4].removeprefix(TITLE_SESSION_PREFIX).removeprefix(SUGGESTION_SESSION_PREFIX).removeprefix(COMPACT_SESSION_PREFIX),
            handle.upstream_session_id,
        )
        handle.body_source = "account_sender"
        handle.instruction_location = handle.input_observation.instruction_location
        return _ModelSubmission(step, handle, raw, headers, account_token)

    def serve_model(self, http, native, *, native_raw=None):
        """交付同一次已认领的模型响应。@param http 当前 TUI 连接。
        @param native 内层 CLI 请求。@param native_raw CLI 原始正文。@return 无。
        """
        # 模型回环仅供隔离开发提供方。受管请求必须经原版进程的直发许可。
        if self.driver.managed_oauth or self.direct is not None:
            http.send_error(403)
            return
        submission = self._claim_model(http.headers, native, native_raw)
        if submission is None:
            http.send_error(409, "No pending model step")
            return
        step, handle = submission.step, submission.handle
        raw, headers = submission.body, submission.headers
        options = {"headers": headers}
        if self.cold_history is not None:
            submission.record_cli_handoff()
        elif getattr(handle, "capture", None) is not None:
            options["capture"] = handle.capture
        send_model = self.driver.launcher.local_model_response
        repair = handle.signature_exchange
        if repair is not None and handle.signature_known:
            prepared = repair(raw)
            if prepared is not None:
                raw, _ = prepared
        with ExitStack() as active:
            try:
                upstream = active.enter_context(send_model(raw, **options))
            except ModelResponseError as error:
                if repair is None or error.signature_evidence is None:
                    raise
                # 只在首帧前等待同轮许可，CLI 与工具账本仍归原步骤。
                restored = repair(raw, error)
                if (
                    restored is None or self.dead.is_set()
                    or (handle.expires_at is not None and handle.expires_at <= time.time_ns() // 1_000_000)
                ):
                    raise
                raw, attempt_id = restored
                try:
                    upstream = active.enter_context(send_model(raw, **options))
                except ModelResponseError as final_error:
                    # 本机发送器明确确认尚未出站时，仍交付已经取得的签名拒绝。
                    if final_error.before_send:
                        raise error from None
                    if final_error.source == "local_provider_http":
                        handle.repair_attempt_id = attempt_id
                    raise
                handle.repair_attempt_id = attempt_id
            if upstream.status != 200:
                raw_error = upstream.read(BODY_LIMIT + 1)
                raise ModelResponseError(
                    upstream.status, raw_error if len(raw_error) <= BODY_LIMIT else b""
                )
            if (
                upstream.getheader("Content-Type", "").split(";")[0].strip()
                != "text/event-stream"
            ):
                raise RuntimeError("受管本机提供方没有交付成功的 Messages 事件流")
            http.model_stream_started = True
            http.send_response(200)
            http.send_header("Content-Type", "text/event-stream")
            http.send_header("Connection", "close")
            http.end_headers()
            http.close_connection = True
            for wire in self._model_events(step, upstream):
                http.wfile.write(wire)
                http.wfile.flush()

    def _model_events(self, step, upstream):
        """按外层读取进度观察同一模型流，确认终态后唤醒会话。
        @param step 已认领的模型步骤。@param upstream 原始 SSE 字节流。@return 供内层 CLI 消费的原帧。
        """
        tail = bytearray()
        frames = wire_events(upstream)
        while True:
            try:
                wire, event = next(frames)
            except StopIteration:
                with self.changed:
                    step.source_cut = not self.dead.is_set() and not step.stopped
                break
            except (EOFError, IncompleteRead, OSError) as error:
                with self.changed:
                    step.source_cut = not self.dead.is_set() and not step.stopped
                raise RuntimeError("原模型响应体提前结束") from error
            if (self.reservation["session_id"].startswith(SUGGESTION_SESSION_PREFIX)
                    and event is not None and event.get("type") == "content_block_start"
                    and event.get("content_block", {}).get("type") in ("tool_use", "server_tool_use")):
                # 声明保留用于前缀缓存。建议是文本回复，工具输出不能进入客户端或终端执行。
                event = {"type": "error", "error": {"type": "api_error", "message": "建议回复包含工具调用"}}
                wire = b"event: error\ndata: " + _json(event).encode() + b"\n\n"
            terminal_error = event is not None and event.get("type") == "error"
            with self.changed:
                if self.dead.is_set():
                    raise RuntimeError("模型轮已取消")
                if terminal_error:
                    # 上游已建立 SSE 时保留其原始 error 记录，不能伪造正常 message_stop。
                    step.source_cut = True
                    self._publish([wire])
                    self.finished = True
                    self.expected = None
                    self.changed.notify_all()
            if terminal_error:
                yield wire
                return
            public = wire
            if (self.cold_history is not None and event is not None
                    and event.get("type") == "content_block_start"
                    and event.get("content_block", {}).get("type") == "tool_use"):
                block = event["content_block"]
                tool = self.cold_history.tools.get(block.get("name"))
                if tool is None:
                    raise ValueError("模型工具不属于当前会话的 MCP 声明")
                # 内层使用原生 MCP 名称，外层仍用客户工具名称和同一模型调用 ID。
                event = {**event, "content_block": {**block, "name": tool["name"]}}
                public = b"event: content_block_start\ndata: " + _json(event).encode() + b"\n\n"
            self._observe(step, event)
            with self.changed:
                if step.stopped:
                    if len(tail) + len(wire) > BODY_LIMIT:
                        raise ValueError("模型终态后的数据超限")
                    tail.extend(wire)
                else:
                    self._publish([public])
            yield wire
        with self.changed:
            if not step.stopped or not tail:
                raise ValueError("模型事件在终态之前结束")
            step.final = [bytes(tail)]
            self.changed.notify_all()

    def events(self, handle, command):
        """本轮原生事件的迭代器。@param handle 认领。@param command 发送指令。@return SSE 分帧。"""
        with self.changed:
            if self.claim is not handle or self.dead.is_set():
                raise RuntimeError("交互会话已失效")
            self.finished = False
            self.control_id = uuid4().hex
            if command.get("stream_diagnostics") is True:
                handle.stream_diagnostics = StreamDiagnostics(self.control_id)
            self._publish_control()
            self.agent_offers = {}
            self.step = WireStep(handle.tools)
            self.outgoing_replies.clear()
            if self.direct is not None:
                self.direct.outgoing_replies.clear()
            self.continuation_retry = (
                (self.receipt_revision, handle.request_digest, handle.native_stream_limit,
                 handle.reservation.get("reservation_id"))
                if handle.kind in ("continuation", "recovered") else None
            )
            self.history = handle.history
            self.answers = {} if handle.kind == "recovered" else handle.answers
            self.wait_until = None
            self.changed.notify_all()
            if handle.kind != "continuation":
                self.launch_token = None if self.oauth_file else handle.account_token
                self.start(command)
        keepalive = None
        while True:
            heartbeat = None
            with self.changed:
                initializing = not self.startup_complete.is_set() and self.startup_until is not None
                timeout = 120
                if initializing:
                    timeout = max(0, self.startup_until - time.monotonic())
                elif keepalive is not None:
                    timeout = keepalive.wait(time.monotonic())
                if not self.changed.wait_for(
                    lambda: self.frame_batch or self.dead.is_set() or self.finished
                    or initializing and self.startup_complete.is_set(), timeout
                ):
                    if keepalive is not None and not initializing:
                        heartbeat = keepalive.frame(time.monotonic())
                    if heartbeat is None:
                        self.abort(TimeoutError("原生初始化超时" if initializing else "原生事件流长时间无响应"),
                                   stage="startup_initialization" if initializing else "stream_wait")
                if initializing and self.startup_complete.is_set() and not self.frame_batch and not self.dead.is_set():
                    continue
                if self.dead.is_set() and not self.frame_batch:
                    if self.failure is None:
                        self.abort(RuntimeError("原生事件流已中断"), stage="process_exit")
                    raise self.failure
                batch, self.frame_batch = self.frame_batch, []
                finished = self.finished
                self.changed.notify_all()
            if heartbeat is not None:
                yield heartbeat
                continue
            # 只有同一上游已返回 HTTP 200/SSE，才允许公开流在缺少正文时继续等待。
            if keepalive is None and getattr(handle, "upstream_sse_opened", False):
                keepalive = _StreamKeepalive(time.monotonic())
            if keepalive is not None:
                keepalive.observe(batch, time.monotonic())
            if (self.direct is not None and self.step is not None and batch is self.step.final
                    and self.direct.projection is not None and self.direct.projection.usage_event is not None):
                yield self.direct.projection.final_usage()
            yield from batch
            if finished:
                handle.completed = True
                return


def _fork_instruction(message):
    content = message["content"]
    if message["role"] != "user" or not isinstance(content, list) or len(content) < 2:
        return None
    instruction = content[-1]
    if (instruction.keys() == {"type", "text"} and instruction["type"] == "text"
            and isinstance(instruction["text"], str) and instruction["text"].strip()
            and all(block["type"] == "tool_result" for block in content[:-1])):
        return instruction["text"]
    return None


def _receipt_question(replies):
    # 只解释回执之外的用户文本。完全相同的回执、工具输出里的指令及系统通知仍走原路径。
    result = False
    for row in replies:
        if row["role"] != "user":
            continue
        content = row["content"]
        for block in ([{"type": "text", "text": content}] if isinstance(content, str) else content):
            if block["type"] == "tool_result":
                result = True
            elif result and block["type"] == "text":
                text = block["text"].strip()
                if text and not (text.startswith("<system-reminder>") and text.endswith("</system-reminder>")):
                    return True
    return False


def _fork_key(identity, history):
    return (*identity, "receipt-fork", history)


def _cc_fork_scope(body, reservation):
    # 历史另按已交付工具组比较，响应表示可以随原版客户端选择变化。
    options = {key: value for key, value in body.items() if key not in ("messages", "stream")}
    return digest([options, reservation.get("model_headers") or {}, reservation.get("body_policy"),
                   reservation.get("input_format")])


def _receipt_request(body, reservation, *, cache_ttl=None, previous=None):
    # 只绑定实际支持的生成参数和返回表示，连接 ID 与预留期限可随重试变化。
    policy = reservation.get("body_policy")
    if cache_ttl is not None and cache_ttl != (policy["ttl"] if policy else "off"):
        # 原生续轮沿根轮的 TTL。网关省略默认策略，摘要也要沿用这种旧表示。
        policy = {**(policy or {"sub2api": False, "adaptive": False}), "ttl": cache_ttl}
        if cache_ttl == "off" and not policy["sub2api"] and not policy["adaptive"]:
            policy = None
    input_format = reservation.get("input_format")
    scope = (dict(reservation.get("model_headers") or {}), policy, input_format)
    choice = body.get("tool_choice", {"type": "auto"})
    tools = body.get("tools")
    equivalents = equivalent_auto_tool_choices(choice) if choice is not None else ()
    # 同次提交的实参只有表示差异时，仍等待持有原请求的 actor 收口。
    def compare_row(row):
        blocks = row.get("content")
        if not isinstance(blocks, list) or not any(block.get("type") == "tool_use" for block in blocks):
            return row
        return {**row, "content": [_canonicalize_json(block) if block["type"] == "tool_use" else block
                                    for block in blocks]}

    normalized = {**body, "messages": [compare_row(row) for row in body["messages"]]}
    if not isinstance(tools, list) or not tools or native_input(body, input_format):
        request = digest([normalized, *scope])
        if previous is not None and request != previous and digest([body, *scope]) == previous:
            return previous
        return request
    normalized["tools"] = [custom_tool_type(tool) for tool in tools]
    if equivalents:
        normalized["tool_choice"] = equivalents[0]
    request = digest([normalized, *scope])
    if previous is not None and previous != request:
        # 旧写入者仍按原表示保留认领摘要。匹配原摘要后才沿用数据库的条件写入。
        normalized["messages"] = body["messages"]
        for declarations in legacy_custom_tool_lists(tools):
            normalized["tools"] = declarations
            for shape in equivalents or (choice,):
                if equivalents:
                    if shape is None:
                        normalized.pop("tool_choice", None)
                    else:
                        normalized["tool_choice"] = shape
                if digest([normalized, *scope]) == previous:
                    return previous
    return request


def _native_receipt_fallback(body, reservation, native_limit, *, cache_ttl=None):
    limit = body.get("max_tokens")
    if (native_limit is not None and body.get("stream") is False and type(limit) is int
            and 0 < limit < native_limit and reservation.get("input_format") == "claude_code"
            and native_input(body, "claude_code")):
        # 只还原此次前后两种表示的差异，用完整原摘要验证其他参数与真实回执。
        original = {**body, "stream": True, "max_tokens": native_limit}
        return _receipt_request(original, reservation, cache_ttl=cache_ttl)
    return None


def _receipt_retry(body, reservation, previous, native_limit, *, cache_ttl=None, history_fallback=False):
    if (_receipt_request(body, reservation, cache_ttl=cache_ttl, previous=previous) == previous
            or _native_receipt_fallback(body, reservation, native_limit, cache_ttl=cache_ttl) == previous):
        return previous
    if history_fallback:
        raise InputRejection("tool_history_changed", detail=ToolHistoryChangeDetail.RECEIPT_MISMATCH)
    raise ValueError("已提交的工具结果或模型参数与重试不符")


def _auto_mode_classifier(body):
    """识别 Claude Code 向模型提交的自动权限判定。@param body 原生 Messages。@return 是否使用独立会话。"""
    if body.get("tools"):
        return False
    policy = native_system_text(body["system"])
    return ("<block>" in policy or "<severity>" in policy) and any(
        block.get("type") == "text" and isinstance(block.get("text"), str) and block["text"].lstrip().startswith("<transcript>")
        for row in body["messages"] if row["role"] == "user" for block in _blocks(row)
    )


def _native_provider_options(body, policy, cache_ttl):
    # 用外层的原名、角色和工具回执构造本轮业务字段，账户认证和计费封口仍由官方引擎生成。
    effective = model_body(body, {**(policy or {"sub2api": False, "adaptive": False}), "ttl": cache_ttl}, native=True, client_marks=True)
    return {"tools": [], **{key: value for key, value in effective.items() if key in NATIVE_PROVIDER_FIELDS}}


def _native_model_betas(options, headers):
    # 子代理可直接从带消息级 system 的首问开始。外层正文与它声明的协议功能必须一起到达模型。
    # 账号身份、认证和 SDK 自身的标识由实际发请求的 CLI 提供。
    # 受管内层 CLI 以 --tools "" 启动，外层真实工具与 Auto Mode 声明的协议 beta 需按白名单透传。
    features = {"compact-2026-01-12", "context-1m-2025-08-07", "context-management-2025-06-27", "prompt-caching-scope-2026-01-05",
                "per-turn-control-2026-07-01", SYSTEM_CLEAR_AT_BETA,
                SYSTEM_EFFORT_BETA, "mid-conversation-tool-changes-2026-07-01", "inline-tools-2026-09-15",
                "advanced-tool-use-2025-11-20", "advisor-tool-2026-03-01", "afk-mode-2026-01-31",
                "effort-2025-11-24", "thinking-display-updates-2026-08-18", "interleaved-thinking-2025-05-14"}
    offered = (value.strip() for value in headers.get("anthropic-beta", "").split(","))
    betas = [value for value in offered if value in features]
    system_rows = [row for row in options.get("messages", ()) if row["role"] == "system"]
    if any("output_config" in row for row in system_rows):
        betas.append("per-turn-control-2026-07-01")
    if any(rule.get("type") == "dangerous_tool_use" for rule in options.get("safeguards", ())):
        betas.append("dangerous-tool-use-2026-09-03")
    return list(dict.fromkeys(betas))


def _without_system_instructions(messages):
    result = []
    for row in messages:
        if row["role"] != "system":
            result.append(row)
        else:
            kept = [block for block in _blocks(row) if native_tool_addition_tool(block) is not None]
            if kept or row.get("output_config") is not None:
                # 剥离系统指令文本时保留动态工具声明及本轮显式参数载体。
                result.append({**row, "content": kept})
    return result


class _Reserved:
    """账号内只准单次提交的交互预留。"""

    def __init__(
        self, actor, kind, history, answers, body, stream, raw, reservation, request_digest=None,
        *, input_observation, direct_options=None,
    ):
        self.actor = actor
        self.kind = kind
        self.history = history
        self.answers = answers
        top_tools = body.get("tools", [])
        self.stream = stream
        self.raw = raw
        self.model_headers = dict(reservation.get("model_headers") or {})
        self.model_header_policy = reservation.get("model_header_policy") == 1
        is_native = native_input(body, reservation.get("input_format"))
        if is_native:
            inline_tools = native_inline_tools(body["messages"])
            if inline_tools:
                seen = {tool["name"] for tool in top_tools}
                self.tools = [*top_tools, *(tool for tool in inline_tools if tool["name"] not in seen)]
            else:
                self.tools = top_tools
        else:
            self.tools = top_tools
        self.direct_options = dict(direct_options or {})
        self.model_betas = []
        if actor.direct is not None and actor.cold_history is not None and actor.cold_history.native_cc:
            self.direct_options.update(_native_provider_options(body, reservation.get("body_policy"), actor.cold_history.cache_ttl))
            if actor.cold_history.projected_messages:
                self.direct_options["messages"] = repair_native_provider_messages(self.direct_options["messages"])
            else:
                self.direct_options["messages"] = sanitize_native_provider_messages(self.direct_options["messages"])
        elif not is_native and actor.direct is not None and actor.cold_history is not None:
            if (choice := self.direct_options.get("tool_choice")) and choice["type"] == "tool":
                self.direct_options["tool_choice"] = {**choice, "name": MCP_PREFIX + choice["name"]}
            # 附带文字和图像属于同一次续轮，完整冻结消息可避免终端只回填工具结果。
            messages = body["messages"]
            offered = next((index for index in range(len(messages) - 1, -1, -1)
                            if messages[index]["role"] == "assistant"), -1)
            receipt_input = kind == "continuation" and any(
                block["type"] != "tool_result" for row in messages[offered + 1:] for block in _blocks(row)
            )
            if "cache_control" in self.direct_options:
                self.direct_options["cache_control"] = json.loads(raw)["cache_control"]
            if (receipt_input or input_observation.projected_documents or actor.cold_history.projected_messages
                    or actor.fork_results or current_cache_markers(messages) or any(row["role"] == "system" for row in messages)
                    or messages[-1]["role"] == "assistant"
                    or kind == "recovered" and actor.cold_history.subagent_reminder()
                    or any(b["type"] == "tool_result" and b.get("is_error") and tool_result_has_images(b)
                           for row in messages for b in _blocks(row))):
                effective = json.loads(raw)["messages"]
                if actor.cold_history.projected_messages:
                    effective = paired_provider_messages(effective)
                self.direct_options["messages"] = actor.cold_history.provider_messages(effective)
        if actor.direct is not None and actor.cold_history is not None:
            if actor.cold_history.system_policy == "ignore" and "messages" in self.direct_options:
                self.direct_options["messages"] = _without_system_instructions(self.direct_options["messages"])
            if "messages" in self.direct_options and (reminder := actor.cold_history.subagent_reminder()):
                self.direct_options["messages"] = append_subagent_reminder(self.direct_options["messages"], reminder)
            self.model_betas = _native_model_betas(self.direct_options, self.model_headers)
            choice = self.direct_options.get("tool_choice", {})
            selected = choice.get("name") if choice.get("type") == "tool" else None
            declarations = actor.cold_history.configured_tool_declarations(selected)
            if selected and actor.cold_history.native_cc:
                matched = [tool for tool in self.direct_options["tools"] if tool["name"] == selected]
                if matched:
                    declarations = matched
            if declarations is not None:
                self.direct_options["tools"] = declarations
        self.cc_fork_scope = (
            _cc_fork_scope(body, reservation)
            if is_native and reservation.get("input_format") == "claude_code"
            and reservation.get("receipt_fork_session_protocol") is True and reservation.get("agent_hint") is None
            else None
        )
        system_rows = [row for row in body["messages"] if row["role"] == "system"]
        self.preserve_model_beta = self.model_header_policy and bool(is_native or system_rows)
        self.system_control_betas = ()
        if system_rows and not is_native:
            self.system_control_betas = tuple(beta for beta, required in (
                (SYSTEM_CLEAR_AT_BETA, any(row.get("clear_at") in ("never", "next_user_message") for row in system_rows)),
                (SYSTEM_EFFORT_BETA, any(row["content"] == [] and "effort" in (row.get("output_config") or {})
                                        for row in system_rows)),
            ) if required)
        self.upstream_session_id = None
        self.reservation = reservation
        self.account_token = None
        self.disconnected = None
        self.quota_headers = None
        self.expires_at = None
        # 原生请求已声明完整的协议上下文。普通 API 的历史管理需要本次实际 CLI 提供能力。
        self.api_context = body.get("context_management") if "metadata" not in body else None
        self.thinking = body.get("thinking")
        self.capture_assembly = False
        self.signature_exchange = None
        self.signature_known = False
        self.repair_attempt_id = None
        self.stream_diagnostics = None
        self.body_source = None
        self.input_observation = input_observation
        self.instruction_location = None
        self.sent = self.completed = False
        self.foreground = None
        self.request_digest = request_digest
        limit = body.get("max_tokens")
        self.native_stream_limit = (
            limit if stream and is_native and reservation.get("input_format") == "claude_code"
            and type(limit) is int and limit > 0 else None
        )

    @property
    def cli_version(self) -> str | None:
        """报告本轮实际交互进程的版本。@return 原生发送已开始时的 CLI 版本。"""
        return self.actor.cli_version if self.body_source == "interactive_cli" else None

    @property
    def upstream_session_binding(self) -> str | None:
        """报告原生热会话或有效回执已固定的身份。@return 池 ID、旧会话标记，或新分配状态。"""
        if self.kind == "new":
            return None
        if self.actor.process is not None:
            return self.actor.upstream_session_id or "legacy"
        storage = getattr(self.actor.driver.launcher, "STORAGE", None)
        if storage is None:
            return "legacy"
        # 能力版本同时核对宿主启动器；旧宿主继续沿原协议加载新内核。
        from tui_workspace_launch import bound_upstream_session
        return bound_upstream_session(self.actor.reservation, storage) or "legacy"

    @property
    def session_origin(self) -> str | None:
        """返回本次尝试对应的实际会话来源。@return 复用或启动来源。"""
        if self.kind == "continuation":
            return "live_process"
        return self.actor.launch_observation.origin

    def send(self, command):
        """实际启动或恢复一个模型步骤。@param command 已核验工作区。@return 逐帧输出。"""
        actor = self.actor
        token = command.pop("account_token", None)
        file = command.pop("oauth_file", None)
        with actor.changed:
            if self.sent or actor.claim is not self or actor.dead.is_set():
                raise ValueError("原预留已提交或已取消")
            if self.kind == "continuation" and actor.oauth_file != (file is not None):
                raise ValueError("原工具回执的凭据模式已变化")
            if file is not None:
                home, _ = actor.driver.launcher.session_paths(command)
                directory = home / ".claude"
                if actor.credential_dir is not None and actor.credential_dir != directory:
                    raise ValueError("本轮凭据文件与原会话目录不符")
                actor.credential_dir = directory
                try:
                    actor.driver.launcher.publish_oauth_file(directory, file)
                except (OSError, ValueError):
                    # 此时本轮工具凭据尚未交给 CLI，网关可归还原工具回执。
                    raise ModelResponseError(503, _json({"type": "error", "error": {
                        "type": "api_error", "message": "V2 完整账号凭据不可用",
                    }}).encode(), source="oauth_file_before_model") from None
                token = file["access_token"]
                self.expires_at = file["expires_at"]
        with actor.driver.lock, actor.changed:
            if self.sent or actor.claim is not self or actor.dead.is_set():
                raise ValueError("原预留已提交或已取消")
            if self.kind == "new" and actor.agent_offer is not None:
                if not actor.driver._valid_agent(actor.agent_offer, actor.identity[-1], actor.agent_messages):
                    raise SubagentBindingError("子代理所属原轮已结束或取消")
                actor.prior_agent_messages = actor.agent_offer.submitted_messages
                actor.agent_offer.submitted = True
                actor.agent_offer.submitted_messages = actor.agent_messages.copy()
            self.capture_assembly = command.get("capture_assembly") is True
            self.upstream_session_id = command.get("upstream_session_id")
            if self.actor.driver.native_session_pool_protocol == 2:
                selected = command["workspace"].get("upstream_session_id")
                if "upstream_session_id" not in command["workspace"] and self.kind != "new":
                    storage = getattr(actor.driver.launcher, "STORAGE", None)
                    if storage is not None:
                        from tui_workspace_launch import bound_upstream_session
                        selected = bound_upstream_session(actor.reservation, storage)
                if self.upstream_session_id is not None and (
                        selected is None or UUID(self.upstream_session_id) != UUID(selected)):
                    raise ValueError("V2 上游会话与可信工作区绑定不符")
                if actor.process is not None:
                    if ((actor.upstream_session_id is None) != (selected is None)
                            or selected is not None and UUID(actor.upstream_session_id) != UUID(selected)):
                        raise ValueError("V2 热进程的上游会话已固定")
                    selected = actor.upstream_session_id
                actor.upstream_session_id = selected
                if self.upstream_session_id is not None:
                    self.upstream_session_id = selected
            if self.answers:
                recorded = actor.driver.checkpoints.submit(
                    actor.identity, actor.receipt_revision, self.request_digest, False,
                    recovery_preflight=self.kind == "recovered",
                    **({"attempt_id":self.reservation.get("reservation_id")} if self.kind == "recovered" else {}),
                )
                if self.kind == "recovered" and not recorded:
                    raise ValueError("此恢复许可已消费或过期")
                if self.kind == "recovered":
                    actor.recovery_attempt = (actor.receipt_revision, self.request_digest,
                                              self.reservation.get("reservation_id") or self.request_digest)
            else:
                actor.driver.checkpoints.discard(actor.identity)
            if self.kind != "continuation":
                actor.oauth_file = file is not None
            self.account_token = token
            self.sent = True
            actor.driver._acknowledge_agents(actor, self.answers)
            if actor.fork_origin is not None:
                actor.driver._release_parked(actor.identity, actor.fork_origin, {})
        if actor.direct is not None and self.signature_known and self.signature_exchange is not None:
            # 模型步骤和出站许可共用同一份修复历史，原版 CLI 仍负责组装与序列化。
            options = self.direct_options
            raw = encode({"messages": options["messages"]}) if "messages" in options else self.raw
            if (prepared := self.signature_exchange(raw)) is not None:
                messages = json.loads(prepared[0])["messages"]
                if "messages" not in options:
                    messages = actor.cold_history.provider_messages(messages)
                    if reminder := actor.cold_history.subagent_reminder():
                        messages = append_subagent_reminder(messages, reminder)
                options["messages"] = messages
        return self.actor.events(self, command)

    def bind_classifier_workspace(self, command):
        """关联本次判定的临时目录与原进程生命周期。@param command 已认领的提交。@return 无。"""
        actor = self.actor
        with actor.changed:
            if not actor.classifier or actor.claim is not self or actor.dead.is_set():
                raise ValueError("本次权限判定预留已失效")
            actor.transient_workspace = actor.driver.launcher.transient_workspace(actor.reservation, command)

    def close(self):
        """取消未提交预留，或在终态归还原进程。@return 无。"""
        actor = self.actor
        replaced = None
        with actor.changed:
            self.account_token = None
            cleanup = self.completed or actor.retired.is_set()
            if cleanup:
                self.raw = None
            if actor.claim is not self:
                return
            if cleanup and actor.direct is not None:
                actor.direct.release_completed(self)
            actor.claim = None
            if self.completed and self.kind == "new" and actor.replaces_receipt:
                replaced = actor.fork_origin
            if self.sent and (not self.completed or not actor.expected or actor.handed_back or actor.classifier
                              or self.reservation.get("agent_summary")):
                step = actor.step
                actor.completed_normally = (
                    self.completed
                    and step is not None
                    and step.stopped
                    and bool(step.final)
                )
                actor.abort()
            if not self.sent and self.kind != "continuation":
                actor.abort()
            actor.changed.notify_all()
        if replaced is not None:
            with actor.driver.lock:
                actor.driver._park_replaced_receipt(replaced)
        if actor.dead.is_set() and actor.worker is None:
            actor.driver._retire(actor)


class SessionDriver:
    """绑定当前账号的真实 TUI 会话。

    受管宿主切换默认内核后，原内核继续处理尚在进行的会话和工具回执。
    @param config 受信预留配置。@param launcher 原版账号启动器。
    """

    interrupted_receipt_handoff = 1
    subagent_prompt_protocol = 1

    def __init__(self, config, launcher=None, capacity=None, *, room=None):
        """创建该账号的进程表。@param config 源配置。@param launcher 受信启动器。
        @param capacity 账号容量。@param room 资源准入来源。@return 无。
        """
        if launcher is None:
            import tui_sender_launch as launcher
        self.launcher = launcher
        self.checkpoints = ReceiptCheckpoints(getattr(launcher, "STORAGE", None))
        self.managed_oauth = getattr(launcher, "managed_oauth_enabled", lambda: False)()
        self.oauth_file_available = getattr(launcher, "file_oauth_enabled", lambda: False)()
        self.direct_mode = getattr(launcher, 'direct_model_enabled', lambda: False)()
        self.native_session_pool_protocol = 2 if getattr(launcher, "SESSION_POOL_PROTOCOL", None) == 2 else None
        self.cli_version = getattr(launcher, "configured_cli_version", lambda: None)()
        # 编排每个 HTTP 并发配置两个预留。等待新 TUI 的队列必须留下至少一个传输名额还工具。
        limit = max(1, config["max_reservations"] // 2)
        self.unlimited_memory = False
        self.room = room
        if capacity is None:
            concurrency = config.get("request_concurrency")
            override = tui_process_override()
            if concurrency is None and override is None and room is None:
                # 旧编排保留旧驻留配置，原镜像可以独立回退。正式编排显式交付原始请求并发。
                memory = Path("/sys/fs/cgroup/memory.max").read_text().strip()
                self.unlimited_memory = memory == "max"
                physical = limit + 1
                if not self.unlimited_memory:
                    physical = min(physical, max(0, int(memory) // TUI_PROCESS_MEMORY - 1))
            else:
                desired = tui_configured_processes(concurrency, override) if room is None else room.limit
                self.room = room if room is not None else TuiProcessRoom(configured=desired)
                physical = self.room.limit
                limit = max(1, physical - 1)
                print(_json({"event": "v2_cli_capacity", "request_concurrency": concurrency,
                             "process_limit": desired, "physical_limit": physical,
                             "sender_memory": self.room.sender_memory, "node_shared": self.room.shared}),
                      file=sys.stderr, flush=True)
            capacity = TuiCapacity(
                physical,
                budget_bytes=(physical + 1) * TUI_PROCESS_MEMORY,
                fixed_reserve_bytes=TUI_PROCESS_MEMORY,
                per_process_reserve_bytes=TUI_PROCESS_MEMORY,
                max_waiters=config["max_reservations"] - 1,
            )
        self.capacity = capacity
        self.ordinary_limit = limit
        self.lock = Condition()
        self.waiters = deque()
        self.max_waiters = config["max_reservations"] - 1
        self.sessions = {}
        self.background_agents = {}
        self.parked_agents: dict[tuple, _ParkedAgents] = {}
        self.closed = False

    def supported_cli_versions(self) -> tuple[str, ...]:
        """报告当前账号驱动支持并已就绪的官方 CLI 版本集合。@return 可供协商的版本元组。"""
        if not self.direct_mode:
            return ("2.1.293",)
        probe = getattr(self.launcher, "supported_cli_versions", None)
        if callable(probe):
            return tuple(probe())
        return ("2.1.293",)

    def observed_cli_version(self):
        """取得已启动的实际版本；两版并存时留给逐请求诊断。@return 版本或空。"""
        with self.lock:
            versions = {actor.cli_version for actor in self.sessions.values()
                        if actor.process is not None and not actor.dead.is_set()}
            if versions:
                return versions.pop() if len(versions) == 1 else None
            return getattr(self, 'last_started_cli', None)

    def ready(self):
        """检查账号受权启动能力。@return 已装配、获准且可以分配原版进程。"""
        try:
            return (
                not self.closed
                and self.capacity.snapshot().limit > 0
                and (not self.managed_oauth or (self.direct_mode and self.oauth_file_available))
                and (os.environ.get("V3_DEPLOYMENT_ID") != "us" or self.managed_oauth)
                and self.launcher.account_ready()
            )
        except (ValueError, OSError):
            return False

    def idle(self):
        """查看账号有无仍等候客户端的原生进程。@return 是否完全空闲。"""
        with self.lock:
            return not self.sessions

    def receipt_idle(self, identity):
        """检查原轮和它的子进程。@param identity 已认证的原账号、代次、主体与会话。@return 原轮是否已退出。"""
        with self.lock:
            # 同一客户端会话的 Agent 可比父进程活得更久，须等待原会话的全部相关进程。
            return not (any(key[:5] == identity for key in self.sessions)
                        or any(waiter.actor_key[:5] == identity for waiter in self.waiters))

    def receipt_group_idle(self, identity, group):
        """沿原状态协议探测工具组。@param identity 原身份。@param group 组摘要。@return 是否可按退出对账。"""
        return self.receipt_group_status(identity, group) == "idle"

    def receipt_group_status(self, identity, group):
        """核对工具组的进程和冷续证明。@param identity 原身份。@param group 组摘要。@return 进程、冷续或空闲状态。"""
        with self.lock:
            if any(ticket.actor_key[:5] == identity for ticket in self.waiters):
                return "live"
            for actor in self.sessions.values():
                if actor.identity[:5] != identity:
                    continue
                with actor.changed:
                    if actor.claim is not None or not actor.expected or not actor.finished:
                        return "live"
                    ids = sorted(b["id"] for b in actor.expected if b["type"] == "tool_use")
                    if digest(ids) == group:
                        return "live"
            return "parked" if self.checkpoints.parked(identity, group) else "idle"

    def _tool_started_question(self, actor_key, group, body, reservation, prefix, cache_ttl):
        if group is None or group[0] != actor_key:
            return False
        proof = self.checkpoints.tool_started_history(actor_key, group[2])
        if proof is None or proof[0] != prefix:
            return False
        original, expected, request = proof
        if _receipt_request(body, reservation, cache_ttl=cache_ttl, previous=request) == request:
            return False
        try:
            tool_receipts(body["messages"], original, expected, input_format=reservation.get("input_format"),
                          checkpoint=True, calls_only=True, prefix_digest=prefix)
        except ValueError:
            return False
        return True

    def _take_install_receipt(self, reservation, key, body, prefix, returned, input_format, *,
                              allow_rewrite, question, cache_ttl):
        """核对并转交同一安装前驱的回执。
        @param reservation 受信准备身份。@param key 新代次完整身份。@param body 本次冻结正文。
        @param prefix 回执前缀摘要。@param returned 本次结果。@param input_format 客户端布局。
        @param allow_rewrite 是否可按原生计划导入改写历史。@param question 完整 CC 回执后有新增用户指令。
        @param cache_ttl 本轮冻结的缓存期限。@return 目标身份及已核对的前缀改写修订。
        """
        previous = reservation["receipt_generation"]
        if (type(previous) is not int or not 0 < previous < key[2]
                or not reservation["continuation_only"] or not returned):
            raise InputRejection("unrecoverable_tool")
        old_key = (*key[:2], previous, *key[3:])
        ids = [block["tool_use_id"] for block in returned]
        # 转交后准备可能中断。按同一工具组查询两代，旧代的其它历史检查点不能挡住重试。
        for scope in (old_key, key):
            group = self.checkpoints.agent_tool(scope, prefix, ids, fork=allow_rewrite)
            if group is None:
                continue
            source, _, revision = group
            try:
                proof = self.checkpoints.find(source)
            except InputRejection as error:
                # 已停止的前驱仍持有防重记录。将已核对的历史交给网关另领生成，原修订留在原代次。
                if (scope == old_key and question and error.code == "outstanding_tool"
                        and self._tool_started_question(source, group, body, reservation, prefix, cache_ttl)):
                    raise InputRejection("tool_history_changed",
                                         detail=ToolHistoryChangeDetail.INSTALL_INTERRUPTED_RECEIPT) from None
                raise
            if proof is None or proof[4] != revision:
                continue
            rewritten = allow_rewrite and proof[1] != prefix
            tool_receipts(body["messages"], prefix if rewritten else proof[1], proof[2], input_format=input_format,
                          checkpoint=True, calls_only=rewritten, prefix_digest=prefix)
            if scope == key:
                return source, revision if rewritten else None
            target = (*source[:2], key[2], *source[3:])
            with self.lock:
                if (target in self.sessions or not self.checkpoints.move_install_waiting(
                        source, target, revision, old_key, key, digest(sorted(ids)))):
                    raise InputRejection("unrecoverable_tool")
            return target, revision if rewritten else None
        raise InputRejection("unrecoverable_tool")

    def _rewritten_receipt(self, messages, prefix, group, input_format):
        if group is None:
            return False
        original, expected, revision = group
        proof = self.checkpoints.find(original, for_fork=True)
        if proof is None or proof[4] != revision or proof[1] == prefix:
            return False
        try:
            # 允许新轮使用改写过的前文，原组的调用参数和完整回执仍须匹配。
            tool_receipts(messages, prefix, expected, input_format=input_format, checkpoint=True,
                          calls_only=True, prefix_digest=prefix)
        except ValueError:
            return False
        return self.checkpoints.waiting_revision(original, revision)

    def _unrelated_checkpoint(self, actor_key, returned):
        """核对持久化检查点是否与当前提交的工具回执完全无关，避免旧根修订误伤新分支。

        @param actor_key 当前查询的会话身份。
        @param returned 本次提交的 tool_result 块列表。
        @return 检查点存在且与本次工具 ID 集合无任何交集时返回 True。
        """
        proof = self.checkpoints.find(actor_key, for_fork=True)
        if proof is None:
            return False
        expected_ids = {
            block["id"] for block in proof[2]
            if isinstance(block, dict) and block.get("type") == "tool_use" and isinstance(block.get("id"), str)
        }
        returned_ids = {
            block["tool_use_id"] for block in returned
            if isinstance(block, dict) and isinstance(block.get("tool_use_id"), str)
        }
        # 只要与检查点存在任一工具 ID 重叠就继续保留原 409 防重，防止部分回执绕过保护。
        return bool(expected_ids) and bool(returned_ids) and expected_ids.isdisjoint(returned_ids)

    def _retire(self, actor):
        with actor.changed:
            directory, actor.credential_dir = actor.credential_dir, None
            transient, actor.transient_workspace = actor.transient_workspace, None
            if directory is not None:
                try:
                    self.launcher.clear_oauth_file(directory)
                except OSError:
                    # 下次事件源取得独占监听锁后定向回收；处理错误仍归还当前进程名额。
                    pass
            if transient is not None:
                try:
                    transient.cleanup()
                except OSError:
                    print(_json({"event": "v2_classifier_workspace_cleanup", "result": "failed"}),
                          file=sys.stderr, flush=True)
        with self.lock:
            if self.sessions.get(actor.identity) is actor:
                with actor.changed:
                    step = actor.step
                    interrupted = text_cut = tool_delivered = False
                    if ((actor.continuation_retry is not None or actor.recovery_attempt is not None)
                            and step is not None and step.claimed):
                        exited = actor.process is None or actor.process.poll() is not None
                        can_retry = exited and not actor.completed_normally
                        interrupted = can_retry and step.partial_client_tool and step.source_cut
                        direct = actor.direct
                        if not interrupted and direct is not None:
                            projection = direct.projection
                            tool_delivered = (projection is not None and projection.handle.stream
                                              and projection.tools_delivered)
                            if can_retry and not tool_delivered and not step.protect_tool_replay:
                                interrupted, text_cut = actor._direct_interruption(step)
                        if interrupted and actor.continuation_retry is not None and actor.recovery_attempt is None:
                            revision, request, native_limit, reservation_id = actor.continuation_retry
                            try:
                                recorded = self.checkpoints.mark_interrupted_tool(actor.identity, revision, request, native_limit)
                            except (OSError, SQLiteError):
                                recorded = False
                            print(_json({"event": "tui_interrupted_tool_receipt", "reservation_id": reservation_id,
                                         "recorded": recorded}), file=sys.stderr, flush=True)
                    if actor.recovery_attempt is not None:
                        revision, request, attempt = actor.recovery_attempt
                        try:
                            self.checkpoints.finish_recovery(actor.identity, revision, attempt, request,
                                unsubmitted=step is None or not step.claimed,
                                retryable=interrupted or text_cut, completed=actor.completed_normally,
                                tool_delivered=tool_delivered)
                        except (OSError, SQLiteError):
                            print(_json({"event":"tui_recovery_finalization", "reservation_id":attempt,
                                         "result":"unavailable"}), file=sys.stderr, flush=True)
                del self.sessions[actor.identity]
                try:
                    actor.slot.release_after_close()
                finally:
                    if actor.room_lease is not None:
                        actor.room_lease.release_after_close()
                offer = actor.agent_offer
                if offer is not None:
                    # 模型已明确拒绝且没有生成内容。只归还原任务给客户端另发的请求，此处不再投模型。
                    refused = (isinstance(actor.failure, ModelResponseError)
                               and actor.failure.source == "managed_oauth_http" and 400 <= actor.failure.status < 500
                               and actor.step is not None and not actor.step.started)
                    if refused:
                        offer.submitted_messages = actor.prior_agent_messages
                        offer.submitted = actor.prior_agent_messages is not None
                    if not offer.submitted or offer.background_id == actor.identity[-1]:
                        offer.claimed = None
                if not actor.completed_normally:
                    for child in self.sessions.values():
                        if (
                            child.agent_offer is not None
                            and child.agent_offer.parent is actor
                        ):
                            self.checkpoints.discard(child.identity)
                            child.abort()
                for offer in self.background_agents.values():
                    if offer.parent is actor:
                        if not actor.completed_normally:
                            offer.conflicted = True
                        offer.parent = None
                # 已退场祖先只需留下寿命标记，活动子进程无需持有更早的完整依赖链。
                actor.agent_offers.clear()
                actor.agent_offer = None
            with actor.changed:
                if actor.claim is None and actor.direct is not None and actor.direct.projection is not None:
                    # 公开消费先结束时由退场补上清理，保留前面的工具中断证明所需投影。
                    handle = actor.direct.projection.handle
                    handle.raw = None
                    actor.direct.release_completed(handle)
                actor.retired.set()
            self.lock.notify_all()

    def _release_parked(self, identity, fork_origin, notices):
        # 调用点持有驱动锁。只回收已交付工具、当前无模型请求的进程，回执和磁盘历史仍可重建。
        now = time.monotonic()
        for actor in self.sessions.values():
            if actor.identity == identity:
                continue
            with actor.changed:
                if (actor.claim is not None or not actor.expected or actor.parked_at is None
                        or not actor.finished or actor.dead.is_set()):
                    continue
                if fork_origin == (actor.identity, actor.receipt_revision):
                    actor.wait_until = min(actor.wait_until, now + _PARK_SECONDS)
                offer = actor.agent_offer
                hint = actor.reservation.get("agent_hint")
                if (offer is not None and notices.get(hint) == offer.tool_digest
                        and actor.identity[:5] == identity[:5] and offer.parent_identity == identity
                        and all(b["name"] in ("StructuredOutput", "SubagentHandback")
                                for b in actor.expected if b["type"] == "tool_use")):
                    actor.completed_normally = True
                    actor.abort()

    def _park_replaced_receipt(self, origin):
        # 调用点持有驱动锁。只停放被新前文接替的同一修订，晚到的原回执仍可冷恢复。
        parent = self.sessions.get(origin[0])
        if parent is None or not parent.changed.acquire(blocking=False):
            return None
        try:
            if (parent.receipt_revision != origin[1] or parent.claim is not None or parent.receipt_lookups
                    or not parent.finished or not parent.expected or parent.dead.is_set()
                    or parent.parked_at is None or parent.handed_back
                    or any(not offer.receipt_received for offer in parent.agent_offers.values())):
                return None
            return parent if parent._retire_waiting_receipt() else None
        finally:
            parent.changed.release()

    def _relieve_pressure(self, ticket):
        # 每次只选一个进程，已在退场的进程继续计入占用直至回收完成。
        if any(actor.dead.is_set() for actor in self.sessions.values()):
            return
        if ticket.fork_origin is not None and any(
                item.actor_key == ticket.actor_key and item.fork_origin == ticket.fork_origin and item.replaces_receipt
                for item in self.waiters):
            # 已确认的压缩续轮可以先停放自己的旧进程，以便在物理位用尽时接手。
            actor = self._park_replaced_receipt(ticket.fork_origin)
            if actor is not None:
                return actor
        now = time.monotonic()
        candidates = sorted(self.sessions.values(), key=lambda actor: (bool(actor.expected), actor.parked_at or 0))
        for actor in candidates:
            if actor.identity == ticket.actor_key or (
                ticket.fork_origin == (actor.identity, actor.receipt_revision)
            ):
                continue
            # 模型回调持有 actor 锁时可以归还启动份额。回收端已持共享准入锁，只查看当下稳定的候选。
            if not actor.changed.acquire(blocking=False):
                continue
            try:
                if actor.claim is not None or actor.receipt_lookups or not actor.finished or actor.dead.is_set():
                    continue
                if actor.expected:
                    if (actor.parked_at is None or now < actor.parked_at + ticket.pressure_reclaim_secs
                            or actor.wait_until is None or now >= actor.wait_until or actor.handed_back
                            or actor.cold_history is None
                            or not (self.direct_mode and actor.cold_history.native_cc or
                                    actor.cold_history.receipt_boundary() is not None)):
                        continue
                    offers = {key: offer for key, offer in actor.agent_offers.items() if not offer.receipt_received}
                    if offers and not (self.direct_mode and actor.cold_history.native_cc
                                       and actor.reservation.get("receipt_fork_session_protocol") is True):
                        continue
                    if not actor._park_receipt():
                        continue
                    if offers:
                        # 原父轮先落盘。子轮只保留已确认的派工摘要，物理名额仍等原进程真正退出。
                        for offer in offers.values():
                            offer.parent = None
                            offer.parent_identity = actor.identity
                            offer.parked_revision = actor.receipt_revision
                        directed = tuple(b for b in actor.expected if b["type"] == "tool_use" and b["name"] == "SendMessage")
                        self._prune_background()
                        self.parked_agents[actor.identity] = _ParkedAgents(actor.receipt_revision, offers, directed)
                actor.completed_normally = True
                actor.abort()
                return actor
            finally:
                actor.changed.release()

    def _prune_background(self):
        now = time.monotonic()
        for key in [
            key for key, offer in self.background_agents.items() if now >= offer.until
        ]:
            del self.background_agents[key]
        for key, parked in list(self.parked_agents.items()):
            if all(now >= offer.until for offer in parked.offers.values()):
                del self.parked_agents[key]

    def _record_message(self, actor, arguments, *, failed=False, confirmed=False):
        recipient, message = arguments.get("to"), arguments.get("message")
        if not isinstance(recipient, str) or not isinstance(message, str):
            return
        offer = self.background_agents.get((*actor.identity[:5], recipient))
        if (offer is None or offer.parent_identity != actor.identity or offer.conflicted
                or time.monotonic() >= offer.until):
            return
        digest = sha256(message.encode()).digest()
        if confirmed:
            offer.confirmed_messages[digest] += 1
        elif failed:
            if offer.messages[digest] > 1:
                offer.messages[digest] -= 1
            else:
                offer.messages.pop(digest, None)
        else:
            offer.messages[digest] += 1

    def _acknowledge_agents(self, actor, answers):
        self._prune_background()
        expected = actor.expected or ()
        parked = self.parked_agents.get(actor.identity)
        if answers and parked is not None and parked.revision == actor.receipt_revision:
            del self.parked_agents[actor.identity]
            actor.agent_offers.update(parked.offers)
            expected = parked.directed
        newly_bound = set()
        for tool_id in answers.keys() & actor.agent_offers.keys():
            offer = actor.agent_offers[tool_id]
            if offer.receipt_received:
                continue
            offer.receipt_received = True
            hint = _background_agent_id(answers[tool_id])
            if hint is None:
                # 工具回执本身只结束父等待；失败或普通前台结果不能授予后台启动。
                continue
            offer.background_id = hint
            offer.parent_identity = actor.identity
            key = (*actor.identity[:5], hint)
            prior = self.background_agents.get(key)
            if prior is not None and prior is not offer:
                # 重复标识不能覆盖原工具，且要保留冲突记录直至双方都过期。
                prior.until = max(prior.until, offer.until)
                prior.conflicted = offer.conflicted = True
            elif (
                prior is not None
                or len(self.background_agents) < _BACKGROUND_AGENT_LIMIT
            ):
                self.background_agents[key] = offer
                if offer.submitted and key not in self.sessions:
                    offer.claimed = None
                newly_bound.add(hint)
        # 同一父轮可以同时发出启动与追加消息。收到启动回执才有可核对的收件人。
        for block in expected:
            if block["type"] != "tool_use" or block["name"] != "SendMessage" or block["id"] not in answers:
                continue
            arguments = block.get("input")
            if not isinstance(arguments, dict) or not isinstance(arguments.get("to"), str):
                continue
            failed = answers[block["id"]].get("is_error") is True
            if arguments["to"] in newly_bound:
                if not failed:
                    self._record_message(actor, arguments)
            elif failed:
                self._record_message(actor, arguments, failed=True)
            if not failed:
                self._record_message(actor, arguments, confirmed=True)
        self.lock.notify_all()

    def _claim_agent(self, identity, hint, prompts, extras, ticket, independent_child, foreground_key):
        self._prune_background()
        ticket.foreground = None
        matched = self.background_agents.get((*identity, hint))
        if matched is not None:
            # 已交付的任务只能由同一子 ID 携带新增的原父指令继续。相同请求仍只能认领一次。
            if (
                matched.prompt not in prompts
                or (ticket.groups is not None and matched.group not in ticket.groups)
                or matched.claimed is not None
                or (matched.submitted_messages is not None and not matched.submitted_messages < extras)
                or matched.conflicted
                or not extras <= matched.messages
            ):
                raise SubagentBindingError("子代理与已登记的后台启动回执不符")
            if not extras <= matched.confirmed_messages:
                return None
            matched.claimed = hint
            return matched
        matching = []
        for actor in self.sessions.values():
            if actor.identity[:5] != identity or actor.dead.is_set():
                continue
            with actor.changed:
                matching.extend(
                    offer
                    for offer in actor.agent_offers.values()
                    if not offer.receipt_received and offer.prompt in prompts
                )
        for key, parked in self.parked_agents.items():
            if key[:5] != identity:
                continue
            offers = [offer for offer in parked.offers.values() if offer.prompt in prompts and not offer.receipt_received]
            if offers and self.checkpoints.waiting_revision(key, parked.revision):
                matching.extend(offers)
        if not matching:
            raise SubagentBindingError("子代理缺少原父轮的派工")
        groups = frozenset(offer.group for offer in matching)
        if ticket.groups is None:
            ticket.groups = groups
        elif ticket.groups.isdisjoint(groups):
            raise SubagentBindingError("等待的原父轮已结束或取消")
        # 其它父轮的同提示工具也会造成歧义，但不能成为本次等待的归属。
        offer = matching[0]
        extra_lf = offer.prompt != prompts[0]
        if len(matching) > 1 or extras or (
            extra_lf and not (independent_child and offer.foreground_requested and offer.claimed is None)
        ):
            ticket.exact_receipt_only = True
        if ticket.exact_receipt_only:
            return None
        if offer.claimed is not None:
            raise SubagentBindingError("子代理需要同一会话中唯一待交接的 Agent 工具")
        if extra_lf and foreground_key is not None:
            # 工具组封闭前也有同文重入。仅登记本次准备，不把派工挂到独立进程的授权链。
            ticket.foreground = (foreground_key, offer)
        # 流还可能给出同提示兄弟。只在原模型已封闭该组时按唯一完整提示认领。
        if offer.parent is not None:
            with offer.parent.changed:
                if not offer.parent.step.stopped:
                    return None
                if offer.parent.step.reason != "tool_use":
                    raise SubagentBindingError("父轮没有完成该工具组")
        if extra_lf:
            # 前台工具等子轮完成才返回。多出的 LF 不足以认领派工，仅允许沿公开历史独立启动。
            raise SubagentBindingError("前台子请求与原派工提示并非逐字匹配")
        offer.claimed = hint
        return offer

    def _valid_agent(self, offer, hint, messages):
        if offer.conflicted or time.monotonic() >= offer.until or not messages <= offer.messages:
            return False
        parent = offer.parent
        if offer.receipt_received:
            return (
                offer.background_id is not None
                and offer.background_id == hint
                and (
                    parent is None
                    or not parent.dead.is_set()
                    or parent.completed_normally
                )
            )
        if parent is not None:
            return not parent.dead.is_set()
        return offer.parked_revision is not None and self.checkpoints.waiting_revision(
            offer.parent_identity, offer.parked_revision,
        )

    def _eligible(self, ticket, ordinary_room):
        key, offer = ticket.actor_key, ticket.offer
        if key in self.sessions:
            return False
        if ticket.recovering:
            return True
        if ticket.agent_summary:
            # 父轮可以先于后台任务结束。同一公开会话内仍等工具的子轮也需要权限判定。
            owners = (self.sessions.get(key[:-1]),)
            if ticket.classifier:
                owners = self._waiting_tools_in_scope(key)
            elif ticket.search_query is not None:
                # 同主体同会话的已交付外层 WebSearch 可以借用既有的物理余位。
                owners = (actor for actor in self._waiting_tools_in_scope(key)
                          if any(block["type"] == "tool_use" and block["name"] == "WebSearch"
                                 and isinstance(query := block.get("input", {}).get("query"), str)
                                 and query.strip() == ticket.search_query
                                 for block in actor.expected or ()))
            return ordinary_room or (
                any(owner is not None and owner.expected and not owner.dead.is_set() for owner in owners)
                and not any(w.offer and any(w.offer.waiting_ancestors()) for w in self.waiters)
            )
        if not ordinary_room and ticket.fork_origin is not None:
            parent_key, revision = ticket.fork_origin
            if (parent := self.sessions.get(parent_key)) is not None:
                with parent.changed:
                    # 父进程保留原回执。只有仍等待这一修订的父轮才为分叉借用已有余位。
                    if (parent.receipt_revision == revision and parent.expected is not None
                            and parent.wait_until is not None and time.monotonic() < parent.wait_until
                            and not parent.dead.is_set()):
                        return True
        if not ordinary_room and self.unlimited_memory:
            return False
        return (len(key) == 5 or ticket.fork or offer is not None) and (
            ordinary_room or offer is not None and any(offer.waiting_ancestors())
        )

    def _schedule_reclaim(self, ticket, capacity, resource_shortage, deadline):
        for waiting in self.waiters:
            tier = 2 if self._eligible(waiting, False) else int(self._eligible(waiting, True))
            if not tier:
                continue
            limit = capacity.limit if tier == 2 else self.ordinary_limit
            if capacity.in_use >= limit or (waiting is ticket and resource_shortage):
                if waiting is ticket:
                    self._relieve_pressure(ticket)
                return

    def _waiting_tools_in_scope(self, key):
        return (actor for identity, actor in self.sessions.items()
                if identity[:5] == key[:5] and actor.expected and not actor.dead.is_set())

    def _waiter_dependency(self, ticket):
        # 需要原工具的辅助请求优先，普通请求仍按原传输上限排队。
        if ticket.recovering:
            return 3
        if (ticket.classifier and any(self._waiting_tools_in_scope(ticket.actor_key))
                or ticket.search_query is not None and self._eligible(ticket, False)):
            return 2
        return int(len(ticket.actor_key) == 6 and not ticket.agent_summary)

    def prepare(self, reservation, raw, *, cancel_event=None):
        """只预留身份和物理容量，收到 send 才启动。@param reservation 身份。@param raw 正文。
        @param cancel_event 准备连接断开信号。@return 可单次提交的预留。
        """
        input_observation = MessageInputObservation()
        body, stream, frozen = input_message(
            raw, native=reservation.get("input_format"), session_id=reservation["session_id"],
            body_policy=reservation.get("body_policy"),
            observation=input_observation, direct=self.direct_mode,
        )
        input_format = reservation.get("input_format")
        is_native = native_input(body, input_format)
        web_search = WebSearch.from_request(body) if self.direct_mode and len(body["messages"]) == 1 else None
        if web_search is not None:
            if reservation["continuation_only"] or not reservation.get("receipt_fork_session_protocol"):
                raise InputRejection("unsupported_parameter")
            # 终端由原生工具提交搜索，公开服务器声明不进入普通对话的客户端工具映射。
            body = {key: value for key, value in body.items() if key not in ("tools", "tool_choice")}
        direct_options = direct_model_options(body, native=is_native) if self.direct_mode else None
        if self.direct_mode and is_native and native_dialogue(body) is None:
            raise InputRejection(direct_input_rejection(body["messages"], native_cc=True))
        # 在认领工具回执之前检查退避期，等待结束后客户端仍能将回执交还原进程。
        check_wait = getattr(self.launcher, "check_provider_backoff", None)
        if check_wait is not None:
            check_wait()
        messages = body["messages"]
        identity = tuple(
            reservation[key]
            for key in (
                "account_id",
                "environment_id",
                "generation",
                "principal_id",
                "session_id",
            )
        )
        agent_hint = reservation.get("agent_hint")
        actor_key = identity if agent_hint is None else (*identity, agent_hint)
        summary = reservation.get("agent_summary") is True
        if summary:
            if agent_hint is None or reservation["continuation_only"]:
                raise ValueError("原生进度查询缺少独立预留")
            # 只有认证的网关在核对原工具组后设置此位。用独立 actor 和工作区运行原始正文。
            # 同一个子代理的重复查询串行使用自己的进度工作区，避免每次心跳创建一份持久 HOME。
            actor_key = (*actor_key, "agent-summary")
        offered, returned = split_reply(messages)
        classifier = (is_native and not returned and
                      (reservation.get("permission_classifier") is True or _auto_mode_classifier(body)))
        if classifier:
            # 不同的权限请求可各自等待和提交，父子轮继续持有原工具回执。
            actor_key = (*actor_key, f"auto-mode-classifier-{uuid4().hex}")
        compaction = is_native and identity[4].startswith(COMPACT_SESSION_PREFIX)
        if web_search is not None:
            actor_key = (*actor_key, "web-search", uuid4().hex)
        side_query = summary or classifier or compaction or web_search is not None
        receipt_prefix = None
        if returned and not side_query:
            # 回执查询和认领使用同一冻结正文。进入 actor 锁前一次算出两份摘要。
            history, receipt_prefix = history_and_prefix_digest(messages, offered)
        else:
            history = history_digest(messages)
        policy = reservation.get("body_policy")
        # input_message 已归一顶层思考参数。直发按实际模型的原生计划校验该参数。
        native_body_policy = not policy or not (policy["sub2api"] or (policy["adaptive"] and not self.direct_mode))
        native_cache_ttl = input_observation.cache_ttl or (policy["ttl"] if policy else "off")
        deadline = reservation["deadline_unix_ms"] / 1000
        native_history_allowed = (self.managed_oauth and reservation.get("native_cold_history") is True
                                  and native_body_policy and agent_hint is None and not is_native)
        cc_fork = is_native and input_format == "claude_code" and agent_hint is None
        fork_allowed = native_history_allowed or (self.managed_oauth and cc_fork)
        instruction = (
            _fork_instruction(messages[-1])
            if not side_query and not reservation["continuation_only"] and offered == len(messages) - 2
            and offered >= 0 and agent_hint is None and (not is_native or cc_fork)
            else None
        )

        def remaining():
            result = deadline - time.time()
            if result <= 0 or cancel_event is not None and cancel_event.is_set():
                raise TimeoutError("原版会话预留已取消或到期")
            return result

        checkpoint = None
        native_checkpoint = None
        retire_for_recovery = None
        cold = recovery_history = None
        fork_results = {}
        fork_origin = None
        signed_tool_models = {}
        session_scope = actor_key
        receipt_cli = None
        receipt_group = None
        receipt_question = False
        # 新预留只能导入本次客户端正文，认领现有进程仍需网关发来的原组续轮许可。
        can_import = (self.direct_mode and self.managed_oauth
                      and reservation.get("receipt_fork_session_protocol") is True
                      and (returned or native_history_allowed or is_native and input_format == "claude_code"))
        public_history = can_import and not reservation["continuation_only"]
        history_branch = bool(returned and not side_query and public_history)
        install_revision = None
        if reservation.get("receipt_generation") is not None and not side_query:
            actor_key, install_revision = self._take_install_receipt(
                reservation, actor_key, body, receipt_prefix, returned, input_format,
                allow_rewrite=can_import and is_native, cache_ttl=native_cache_ttl,
                question=can_import and cc_fork and _receipt_question(messages[offered + 1:]),
            )
        if returned and not side_query and can_import and install_revision is None:
            receipt_question = history_branch or (not reservation["continuation_only"]
                                                   and _receipt_question(messages[offered + 1:]))
            receipt_ids = [b["tool_use_id"] for b in returned]
            receipt_group = self.checkpoints.agent_tool(
                session_scope, receipt_prefix, receipt_ids, fork=receipt_question,
            )
            if (receipt_group is None and reservation["continuation_only"]
                    and reservation.get("receipt_generation") is None):
                original_group = self.checkpoints.agent_tool(session_scope, receipt_prefix, receipt_ids, fork=True)
                if is_native and self._rewritten_receipt(messages, receipt_prefix, original_group, input_format):
                    raise InputRejection("tool_history_changed", detail=ToolHistoryChangeDetail.REWRITTEN_RECEIPT)
                if original_group is not None:
                    # 精确前缀失配（如客户端降级或历史改写）时，无论原生 CC 还是普通 API 均须切到签发该工具组的原分支，
                    # 既可继承原分支的防重与在途认领状态，也避免误落回根会话命中无关旧检查点。
                    actor_key = original_group[0]
            if receipt_group is not None:
                actor_key = receipt_group[0]
                consumed = self.checkpoints.consumed_recovery(actor_key, receipt_group[2])
                if consumed is not None:
                    original, native_limit = consumed
                    if (_receipt_request(body, reservation, previous=original) == original
                            or _native_receipt_fallback(body, reservation, native_limit) == original):
                        with self.lock:
                            while (pending := self.sessions.get(actor_key)) is not None:
                                recovery = pending.recovery_attempt
                                if (recovery is None or recovery[0] != receipt_group[2]
                                        or pending.receipt_revision != receipt_group[2] or pending.completed_normally):
                                    break
                                # 私有响应可先于监护退场交付；先等同一次尝试完成持久收口。
                                self.lock.wait(min(remaining(), 0.05))
                        if not self.checkpoints.recovery_available(actor_key, receipt_group[2]):
                            if not self.checkpoints.recovery_can_fork(actor_key, receipt_group[2]):
                                raise InputRejection("recovery_used")
                            # 已中断的生成保留原回执消费记录，独立历史须由网关另取分支认领。
                            if not history_branch:
                                raise InputRejection("tool_history_changed", detail=ToolHistoryChangeDetail.INTERRUPTED_RECEIPT)
        if returned and fork_allowed and not side_query and receipt_group is None and install_revision is None:
            # 有后续工具调用的分支沿当前回执所证明的历史定位自己的账号工作区。
            for index in range(offered - 1, 0, -1):
                if messages[index - 1]["role"] != "assistant" or not _fork_instruction(messages[index]):
                    continue
                candidate = _fork_key(identity, history_digest(messages[:index + 1]))
                proof = self.checkpoints.find(candidate, for_fork=True)
                if proof is not None and proof[1] == receipt_prefix:
                    if reservation.get("receipt_fork_session_protocol") is not True:
                        raise InputRejection("unsupported_parameter")
                    actor_key = candidate
                    break
        if history_branch and not _receipt_question(messages[offered + 1:]):
            # 网关重启后可把同一回执按公开历史重新导入。只沿已核实的父历史和工具组继承版本，
            # 不改变该分支的进程归属、消费状态或准入。
            proof = self.checkpoints.find(actor_key, for_fork=True)
            if proof is not None:
                try:
                    tool_receipts(messages, proof[1], proof[2], input_format=input_format, checkpoint=True,
                                  prefix_digest=receipt_prefix)
                except ValueError:
                    pass
                else:
                    stored_cli = self.checkpoints.cli_version(actor_key, proof[4])
                    # 历史 2.1.321 与缺省回执统一归一化至 2.1.293，保留 2.1.354。
                    receipt_cli = stored_cli if stored_cli in ("2.1.293", "2.1.354") else "2.1.293"
        if receipt_question or history_branch:
            if receipt_group is not None:
                parent_key, expected, revision = receipt_group
                try:
                    fork_results = tool_receipts(messages, receipt_prefix, expected, input_format=input_format,
                                                 checkpoint=True, calls_only=True, prefix_digest=receipt_prefix)
                    fork_origin = (parent_key, revision)
                except ValueError:
                    if not history_branch:
                        raise
                    # 同 ID 的历史被重写时只使用公开正文，不借原进程或父轮名额。
            elif agent_hint is not None and not history_branch:
                raise SubagentBindingError("工具组不属于此子代理的原会话")
            if history_branch:
                fork_results = {block["tool_use_id"]: block for block in returned}
            actor_key = (*session_scope, "receipt-fork", uuid4().hex)
        elif instruction is not None:
            proof = self.checkpoints.find(actor_key, for_fork=True)
            if proof is None:
                raise InputRejection("unrecoverable_tool")
            _, previous, expected, parent_request, revision, boundary = proof
            if not fork_allowed or reservation.get("receipt_fork_session_protocol") is not True:
                raise InputRejection("unsupported_parameter")
            parent_messages = [*messages[:-1], {**messages[-1], "content": messages[-1]["content"][:-1]}]
            parent_body = {**body, "messages": parent_messages}
            fork_results = tool_receipts(parent_messages, previous, expected,
                                         input_format=input_format, checkpoint=True)
            if cc_fork:
                # 完整 CC 继续发送已冻结正文。旧回执有实际提交摘要时仍可验证原输入。
                scope = self.checkpoints.cc_fork_scope(actor_key, revision)
                if (scope is None and parent_request is None) or (
                    scope is not None and scope != _cc_fork_scope(parent_body, reservation)
                ):
                    raise InputRejection("unsupported_parameter")
                if not self.direct_mode:
                    fork_results = {}
            else:
                if boundary is None:
                    raise InputRejection("unsupported_parameter")
                signed_tool_models = boundary.pop("signed_tool_models", {})
                cold = ColdHistory.from_receipt_boundary(parent_body, boundary, direct_options=direct_options)
                if cold is None:
                    raise InputRejection("unsupported_parameter")
                recovery_history = cold.resume_receipts(
                    parent_messages, signed_tool_models=signed_tool_models, prompt=instruction,
                )
                if recovery_history is None:
                    raise InputRejection("unsupported_parameter")
            if parent_request is not None and parent_request != _receipt_request(
                parent_body, reservation, cache_ttl=cold.cache_ttl if cold is not None else None,
                previous=parent_request,
            ):
                raise InputRejection("unsupported_parameter")
            fork_origin = (actor_key, revision)
            actor_key = _fork_key(identity, history)
        elif not side_query and (returned or reservation["continuation_only"]):
            if not returned:
                raise ValueError("缺少原轮工具结果")
            request = _receipt_request(body, reservation)
            active_request, active_ttl = request, native_cache_ttl
            fallback_scope, fallback_request = None, None
            with self.lock:
                while (actor := self.sessions.get(actor_key)) is not None:
                    with actor.changed:
                        actor._retire_expired_receipt()
                        root = actor.cold_history
                        frozen_ttl = root.cache_ttl if root is not None else native_cache_ttl
                        if frozen_ttl != active_ttl:
                            active_ttl = frozen_ttl
                            active_request = (request if active_ttl == native_cache_ttl
                                              else _receipt_request(body, reservation, cache_ttl=active_ttl))
                        prior = actor.claim
                        retiring = actor.dead.is_set()
                        if not retiring and prior is not None and prior.sent:
                            retiring = prior.request_digest == active_request
                            if (not retiring and prior.kind == "continuation" and prior.native_stream_limit is not None
                                    and actor.step is not None and actor.step.partial_client_tool):
                                scope = (prior.native_stream_limit, active_ttl)
                                if fallback_scope != scope:
                                    fallback_scope = scope
                                    fallback_request = _native_receipt_fallback(
                                        body, reservation, prior.native_stream_limit,
                                        cache_ttl=active_ttl if active_ttl != native_cache_ttl else None)
                                retiring = fallback_request is not None and fallback_request == prior.request_digest
                    if not retiring:
                        break
                    # 原网关退出时，发送器可能正在释放同一请求。只等待该步骤的监护线程。
                    self.lock.wait(min(remaining(), 0.05))
                # 监护线程已经完成进程回收才会从此表删除；同一会话的其他子代理独立运行。
                if actor is None:
                    try:
                        checkpoint = self.checkpoints.find(actor_key)
                    except InputRejection as error:
                        # 断流后新增的用户指令可从客户端已确认的旧工具组分叉。原修订继续保护旧请求重发。
                        if (error.code == "outstanding_tool" and is_native and _receipt_question(messages[offered + 1:])
                                and self._tool_started_question(actor_key, receipt_group, body, reservation,
                                                                receipt_prefix, active_ttl)):
                            raise InputRejection("tool_history_changed",
                                                 detail=ToolHistoryChangeDetail.INTERRUPTED_RECEIPT) from None
                        if (can_import and error.code in ("recovery_used", "outstanding_tool")
                                and self._unrelated_checkpoint(actor_key, returned)):
                            checkpoint = None
                        else:
                            raise
                    if checkpoint is None:
                        raise InputRejection(
                            "tool_history_changed" if can_import else "unrecoverable_tool",
                            detail=ToolHistoryChangeDetail.ACTOR_MISSING,
                        )
                else:
                    # 从找到原进程到拿到回执认领始终保留引用，避免同一时刻被容量回收。
                    actor.changed.acquire()
                    actor.receipt_lookups += 1
            if actor is not None:
                try:
                    # 对外终帧可稍早于上一传输线程归还句柄。只等本次已经确认完成的交接。
                    prior = actor.claim
                    while (
                        actor.claim is not None
                        and actor.claim is prior
                        and actor.finished
                        and not actor.dead.is_set()
                    ):
                        actor.changed.wait(min(remaining(), 0.05))
                    if (
                        actor.dead.is_set()
                        or actor.expected is None
                        or actor.claim is not None
                    ):
                        if can_import:
                            # 原样重试及原生降额回退已在上方合流，其余独立输入由完整历史路径承接。
                            claimed = actor.claim
                            if claimed is not None and claimed.sent:
                                # 已有已发送在途认领：仅明确属于另一输入时放行分叉，同请求或未收口认领继续保留 409 防重。
                                if (claimed.request_digest != active_request
                                        and claimed.request_digest != fallback_request):
                                    detail = ToolHistoryChangeDetail.DISTINCT_RECEIPT
                                else:
                                    detail = ToolHistoryChangeDetail.ACTOR_DEAD_OR_CLAIMED
                            elif actor.dead.is_set():
                                # 原进程已永久退场且无已发送认领（含从未 send 的死亡预留）：
                                # 先沿用检查点核验保留 outstanding_tool / recovery_used 防重，再与进程缺失语义对齐。
                                try:
                                    self.checkpoints.find(actor_key)
                                except InputRejection as error:
                                    if (error.code == "outstanding_tool" and is_native
                                            and _receipt_question(messages[offered + 1:])
                                            and self._tool_started_question(actor_key, receipt_group, body, reservation,
                                                                            receipt_prefix, active_ttl)):
                                        raise InputRejection("tool_history_changed",
                                                             detail=ToolHistoryChangeDetail.INTERRUPTED_RECEIPT) from None
                                    if not (can_import and error.code in ("recovery_used", "outstanding_tool")
                                            and self._unrelated_checkpoint(actor_key, returned)):
                                        raise
                                detail = ToolHistoryChangeDetail.ACTOR_MISSING
                            elif claimed is not None:
                                # 原进程仍存活且存在尚未 send 的在途预留：处于 prepare->send 真并发窗口，必须保留 409 拦截。
                                detail = ToolHistoryChangeDetail.ACTOR_DEAD_OR_CLAIMED
                            else:
                                # 原进程存活、无在途认领且未等待任何工具回执（actor.expected is None），
                                # 与期望回执失配同属无并发冲突的分流证明，避免混报 actor_dead_or_claimed 造成 409 死锁。
                                detail = ToolHistoryChangeDetail.RECEIPT_MISMATCH
                            raise InputRejection("tool_history_changed", detail=detail)
                        raise ValueError("原会话未准备接收该工具结果")
                    try:
                        answers = tool_receipts(messages, actor.history, actor.expected, input_format=input_format,
                                                prefix_digest=receipt_prefix)
                    except ValueError:
                        if can_import:
                            raise InputRejection("tool_history_changed", detail=ToolHistoryChangeDetail.RECEIPT_MISMATCH) from None
                        raise
                    if actor.cold_history is not None and actor.cold_history.native_cc and not is_native:
                        raise InputRejection(
                            "tool_history_changed" if can_import else "unsupported_parameter",
                            detail=ToolHistoryChangeDetail.NATIVE_MODE_MISMATCH,
                        )
                    if (actor.cold_history is not None and actor.cold_history.native_cc
                            and not actor.cold_history.explicit_cache()
                            and native_provider_cache_incompatible(
                                body, actor.cold_history.cache_ttl, body_policy=policy,
                                ignore_system_rows=actor.cold_history.system_policy == "ignore",
                            )):
                        # 原活跃进程启用了内层 system 自动缓存，但本轮续轮的提供方断点数或 TTL 顺序
                        # 会与内层 system 断点冲突；可凭原修订冷恢复时退场重建并禁用自动缓存，避免上游 400。
                        checkpoint = self.checkpoints.find(actor_key)
                        if checkpoint is not None and checkpoint[4] == actor.receipt_revision:
                            retire_for_recovery = actor
                    if actor.cold_history is not None and not actor.cold_history.native_cc:
                        # 继续使用原进程的生效设置，校验通过后才把回执交给等待工具。
                        plan = actor.cold_history.receipt_plan(body, direct_options=direct_options)
                        if not native_body_policy or plan is None:
                            raise InputRejection(
                                "tool_history_changed" if can_import else "unsupported_parameter",
                                detail=ToolHistoryChangeDetail.RECEIPT_PLAN_MISMATCH,
                            )
                        requires_recovery = any(tool_result_has_images(answer) or tool_result_is_empty(answer)
                                                for answer in answers.values())
                        # 文本数组和外层断点仅在整轮可恢复时切换。签名缺少来源时仍交回活跃进程。
                        if requires_recovery or (
                            any(tool_result_has_text_blocks(answer) or tool_result_has_cache_marker(answer)
                                for answer in answers.values())
                            and plan.resume_receipts(messages, signed_tool_models=actor.signed_tool_models) is not None
                        ):
                            checkpoint = self.checkpoints.find(actor_key)
                            if checkpoint is None or checkpoint[4] != actor.receipt_revision or checkpoint[5] is None:
                                raise InputRejection("unrecoverable_tool")
                            retire_for_recovery = actor
                    if retire_for_recovery is None:
                        if direct_options and actor.cold_history is None:
                            raise InputRejection(
                                "tool_history_changed" if can_import else "unsupported_parameter",
                                detail=ToolHistoryChangeDetail.MISSING_COLD_HISTORY,
                            )
                        handle = _Reserved(actor, "continuation", history, answers, body, stream, frozen, reservation,
                                           active_request, input_observation=input_observation,
                                           direct_options=direct_options)
                        actor.claim = handle
                        return handle
                finally:
                    actor.receipt_lookups -= 1
                    actor.changed.release()
            if checkpoint is not None:
                branch, previous, expected, prior_request, revision, native_checkpoint = checkpoint
                if install_revision is not None and install_revision != revision:
                    raise InputRejection("unrecoverable_tool")
                rewritten = install_revision is not None
                try:
                    # 安装交接仍消费原修订。仅用已在两代之间核对过的前缀改写建立本轮恢复。
                    answers = tool_receipts(messages, receipt_prefix if rewritten else previous, expected,
                                            input_format=input_format, checkpoint=True, calls_only=rewritten,
                                            prefix_digest=receipt_prefix)
                except ValueError:
                    if can_import:
                        raise InputRejection("tool_history_changed", detail=ToolHistoryChangeDetail.RECEIPT_MISMATCH) from None
                    raise
                if native_checkpoint is None and prior_request is not None:
                    native_limit = self.checkpoints.interrupted_tool_limit(actor_key, revision)
                    request = _receipt_retry(body, reservation, prior_request, native_limit, history_fallback=can_import)

        system_policy = reservation.get("client_system_prompt_policy", "append")
        if native_checkpoint is not None:
            if not native_history_allowed:
                raise InputRejection("unsupported_parameter")
            boundary = dict(native_checkpoint)
            signed_tool_models = boundary.pop("signed_tool_models", {})
            cold = ColdHistory.from_receipt_boundary(body, boundary, direct_options=direct_options)
            if cold is None:
                raise InputRejection(
                    "tool_history_changed" if can_import else "unsupported_parameter",
                    detail=ToolHistoryChangeDetail.RECEIPT_BOUNDARY_MISMATCH,
                )
            request = (_receipt_retry(body, reservation, prior_request, None, cache_ttl=cold.cache_ttl,
                                      history_fallback=can_import)
                       if prior_request is not None else _receipt_request(body, reservation, cache_ttl=cold.cache_ttl))
            recovery_history = cold.resume_receipts(messages, signed_tool_models=signed_tool_models)
            if recovery_history is None:
                reason = (direct_input_rejection(messages, native_cc=is_native)
                          if self.direct_mode else "unsupported_parameter")
                raise InputRejection(reason)
        elif cold is None and (history_branch or native_history_allowed and checkpoint is None
                               or self.direct_mode and is_native):
            storage = getattr(self.launcher, "STORAGE", None)
            reader = partial(read_bound_history, reservation, storage) if storage is not None else None
            if is_native:
                cold = ColdHistory.from_cc(body, restoring_receipt=checkpoint is not None or (history_branch
                                           and not _receipt_question(messages[offered + 1:])),
                                           cache_ttl=native_cache_ttl, read_history=reader, direct_options=direct_options,
                                           ignore_system_prompt=system_policy == "ignore", body_policy=policy)
                if cold is None:
                    fork_results = {}
            else:
                launch_body = body
                if self.direct_mode:
                    dialogue = terminal_dialogue(messages)
                    if dialogue is not None:
                        if history_branch:
                            # 工具组已在原轮执行，只将完整历史交给模型；终端使用内部提示发起新步骤。
                            dialogue = [*dialogue, {"role": "user", "content": RESUME_PROMPT}]
                        if current_cache_markers(dialogue):
                            last = dialogue[-1]
                            blocks = [{k: v for k, v in block.items() if k != "cache_control"} if block["type"] == "text"
                                      else block for block in _blocks(last)]
                            dialogue = [*dialogue[:-1], {**last, "content": blocks}]
                        launch_body = {**body, "messages": dialogue}
                cold = ColdHistory.from_request(launch_body, system_policy, cache_ttl=native_cache_ttl, read_history=reader,
                                                direct_options=direct_options)
        if self.direct_mode and cold is None:
            # 直接改用最后一句提示会遗失已验证的历史及内容属性。
            raise InputRejection(direct_input_rejection(messages, native_cc=is_native))
        if cold is None and (direct_options or system_policy != "append" and not is_native and checkpoint is None):
            raise InputRejection("unsupported_parameter")
        if (cold is not None and agent_hint is None and not side_query and web_search is None
                and (prompt_policy := reservation.get("claude_subagent_prompt")) is not None):
            # 模型提示存于输入计划，公开历史和回执摘要继续比较调用方原文。
            cold = replace(cold, subagent_prompt=prompt_policy)
        if retire_for_recovery is not None:
            # 热续轮会改写空结果和纯文本数组，或移除图片。校验完整回执后沿同一修订恢复。
            with self.lock:
                with retire_for_recovery.changed:
                    if retire_for_recovery.claim is not None or retire_for_recovery.receipt_revision != revision:
                        raise ValueError("原工具回执已经换轮")
                    remaining()
                    retire_for_recovery.abort()
                while self.sessions.get(actor_key) is retire_for_recovery:
                    self.lock.wait(min(remaining(), 0.05))
                if actor_key in self.sessions:
                    raise ValueError("原工具回执已被认领")
        launch_plan = recovery_history or cold
        prompt = launch_plan.submitted_prompt() if launch_plan is not None else prompt_text(messages)
        fork_actor = actor_key != session_scope or web_search is not None
        needs_offer = agent_hint is not None and not side_query and not fork_actor
        independent_child = public_history and is_native and input_format == "claude_code" and needs_offer
        # 沿用原生历史和请求参数的比较口径。JSON 排版和响应表示变化不会形成另一笔首轮。
        foreground_key = ((actor_key, history, _cc_fork_scope(body, reservation))
                          if independent_child and checkpoint is None and not cold.history else None)
        notices = _completed_children(messages) if is_native and not side_query else {}
        opening_history = None
        if cold is not None and cold.native_cc and not side_query:
            opening = next(row for row in messages if row["role"] != "system")
            opening_history = history if len(messages) == 1 else history_digest([opening])
        with self.lock:
            parent = self.sessions.get(fork_origin[0]) if history_branch and fork_origin is not None else None
            replaces_receipt = (opening_history is not None and parent is not None and parent.opening_history is not None
                                and opening_history != parent.opening_history)
            # 子任务已归还时先释放其终结工具占用的位置，父通知本身可能正等这个位置。
            self._release_parked(actor_key, None, notices)
            if agent_hint is not None and not side_query:
                # 公开错误可能先于原进程回收送达。等这个已退出或正退出的子进程释放原名额。
                while (previous_actor := self.sessions.get(actor_key)) is not None and previous_actor.dead.is_set():
                    self.lock.wait(min(remaining(), 0.05))
            if foreground_key is not None:
                # 同一派工从排队到首轮关闭只持有一个在途预留。回执续轮改由已有工具组认领。
                for item in chain(self.waiters, (actor.claim for actor in self.sessions.values())):
                    if item is None or item.foreground is None or item.foreground[0] != foreground_key:
                        continue
                    original = item.foreground[1]
                    if (self.background_agents.get(actor_key, original) is original
                            and self._valid_agent(original, agent_hint, Counter())):
                        raise SubagentAmbiguousError("同一前台子任务的首轮请求仍在处理中")
            if agent_hint is not None and not side_query and (
                actor_key in self.sessions or any(item.actor_key == actor_key for item in self.waiters)
            ):
                if not independent_child:
                    raise SubagentBindingError("此子代理已持有独立进程，工具回执须返回原轮")
                needs_offer = False
            if needs_offer and checkpoint is None:
                try:
                    child_text, extras = _agent_prompt(messages)
                except SubagentBindingError:
                    if not independent_child:
                        raise
                    needs_offer = False
                else:
                    prompts = [sha256(child_text.encode()).digest()]
                    if child_text.endswith("\n"):
                        prompts.append(sha256(child_text[:-1].encode()).digest())
            if independent_child and not needs_offer:
                actor_key = (*session_scope, "client-history", uuid4().hex)
                fork_actor = True
            if (public_history and cold is not None and not returned and not side_query and agent_hint is None
                    and checkpoint is None and not fork_actor and (actor_key in self.sessions
                        or any(waiting.actor_key == actor_key for waiting in self.waiters)
                        or self.checkpoints.find(actor_key, for_fork=True) is not None)):
                # 旧工具组继续使用原身份；新问题的 send/discard 和新工具登记只写自己的分支。
                actor_key = (*session_scope, "client-history", uuid4().hex)
                fork_actor = True
            offer = None
            ticket = _Waiting(actor_key, agent_summary=side_query, classifier=classifier, recovering=checkpoint is not None,
                              fork=fork_actor, fork_origin=fork_origin, replaces_receipt=replaces_receipt,
                              search_query=web_search.query if web_search is not None else None,
                              pressure_reclaim_secs=reservation.get("pressure_reclaim_secs", _PRESSURE_PARK_SECONDS))
            capacity_deadline = None
            reported_room_wait = None
            try:
                while True:
                    if self.closed:
                        raise RuntimeError("当前账号事件源已关闭")
                    if fork_actor and actor_key in self.sessions:
                        raise ValueError("分叉的原会话仍在使用")
                    try:
                        timeout = remaining()
                    except TimeoutError:
                        if ticket.exact_receipt_only and not (cancel_event and cancel_event.is_set()):
                            raise SubagentAmbiguousError("本次预留结束前未收到对应启动回执") from None
                        raise
                    capacity = self.capacity.snapshot()
                    if (side_query and not classifier and capacity.in_use >= capacity.limit and self.sessions
                            and all(actor.expected and actor.claim is None for actor in self.sessions.values())):
                        # 全部物理位都在等外部工具。让进度请求退避，把下一次准入留给真回执。
                        raise TimeoutError("原工具等待已占满账号物理进程额度")
                    if needs_offer and offer is None and checkpoint is None:
                        # 两个相同提示在收到启动回执前无法区分，挂起握手而不占进程。
                        try:
                            offer = ticket.offer = self._claim_agent(
                                identity, agent_hint, prompts, extras, ticket, independent_child, foreground_key
                            )
                        except SubagentBindingError:
                            if not independent_child:
                                raise
                            # 独立请求不继承父代理的授权、工作区或专用容量，按普通请求排队。
                            actor_key = ticket.actor_key = (*session_scope, "client-history", uuid4().hex)
                            fork_actor = ticket.fork = True
                            needs_offer = False
                    if offer is not None:
                        if not self._valid_agent(offer, agent_hint, extras):
                            raise SubagentBindingError("子代理所属原轮已结束或取消")
                        # 回执状态在原 actor 锁下推进，短轮询避免反向持有两个锁。
                        if offer.parent is not None:
                            timeout = min(timeout, 0.05)
                    if capacity.limit == 0:
                        raise TimeoutError("当前账号没有可用的交互进程额度")
                    ordinary_limit = self.ordinary_limit if capacity.ordinary is None else capacity.ordinary
                    ordinary_room = capacity.in_use < ordinary_limit
                    first = next(
                        (
                            item
                            for item in self.waiters
                            if self._eligible(item, ordinary_room)
                        ),
                        None,
                    )
                    can_start = (
                        capacity.in_use < capacity.limit
                        and self._eligible(ticket, ordinary_room)
                        and first in (None, ticket)
                    )
                    node_lease = None
                    resource_shortage = False
                    if can_start and self.room is not None:
                        shared_start = getattr(self.capacity, "take_process_room", None)
                        node_lease, reason = self.room.take() if shared_start is None else shared_start(self.room)
                        if node_lease is None:
                            can_start = False
                            timeout = min(timeout, 0.25)
                            resource_shortage = reason in ("sender_memory", "sender_pids", "node_memory", "node_slots")
                            if reported_room_wait != reason:
                                reported_room_wait = reason
                                print(_json({"event": "v2_cli_capacity_wait", "reason": reason}),
                                      file=sys.stderr, flush=True)
                    if can_start:
                        try:
                            slot = self.capacity.acquire(timeout=0, cancel_event=cancel_event)
                        except BaseException:
                            if node_lease is not None:
                                node_lease.release_after_close()
                            raise
                        actor_reservation = reservation
                        if summary:
                            branch_id = UUID(bytes=sha256(_json(actor_key).encode()).digest()[:16], version=4)
                            actor_reservation = {**reservation, "session_id": AGENT_SESSION_PREFIX + str(branch_id)}
                        elif checkpoint is not None:
                            actor_reservation = {**reservation, "session_id": branch}
                        elif fork_actor or classifier:
                            branch_id = UUID(bytes=sha256(_json(actor_key).encode()).digest()[:16], version=4)
                            actor_reservation = {**reservation, "session_id": AGENT_SESSION_PREFIX + str(branch_id)}
                        elif offer is not None:
                            actor_reservation = {**reservation, "session_id": AGENT_SESSION_PREFIX + str(uuid4())}
                        if checkpoint is not None and self.direct_mode:
                            # 已退役 2.1.321 与缺少版本记录的存量回执统一落回 2.1.293，保留 2.1.354。
                            stored_cli = self.checkpoints.cli_version(actor_key, revision)
                            receipt_cli = stored_cli if stored_cli in ("2.1.293", "2.1.354") else "2.1.293"
                        if receipt_cli is not None and self.direct_mode:
                            actor_reservation = {**actor_reservation, 'cli_version': receipt_cli}
                        actor = _Actor(
                            self,
                            actor_key,
                            actor_reservation,
                            {
                                k: body[k]
                                for k in ("model", "max_tokens", "thinking")
                                if k in body
                            },
                            prompt,
                            slot,
                            offer,
                        )
                        actor.room_lease = node_lease
                        actor.classifier = classifier
                        actor.cold_history = cold
                        actor.opening_history = opening_history
                        actor.web_search = web_search
                        actor.recovery_history = recovery_history
                        if fork_actor or classifier:
                            # 通知 sender 为本次独立进程绑定分支目录，避免写入正在等回执的父目录。
                            actor.fork_session = actor_reservation["session_id"]
                            actor.fork_borrowed_slot = (
                                (fork_origin is not None or classifier or web_search is not None) and not ordinary_room
                            )
                            actor.fork_origin = fork_origin
                            actor.replaces_receipt = replaces_receipt
                            actor.fork_results = fork_results
                        actor.signed_tool_models = signed_tool_models
                        if checkpoint is not None:
                            actor.receipt_revision = revision
                        if offer is not None:
                            actor.agent_messages = extras
                        self.sessions[actor_key] = actor
                        handle = _Reserved(
                            actor,
                            "recovered" if checkpoint is not None else "new",
                            history,
                            answers if checkpoint is not None else {},
                            body,
                            stream,
                            frozen,
                            reservation,
                            request if checkpoint is not None else None,
                            input_observation=input_observation,
                            direct_options=direct_options,
                        )
                        handle.foreground = ticket.foreground
                        actor.claim = handle
                        return handle
                    if agent_hint is not None and not side_query and (offer is not None or not needs_offer or ticket.recovering):
                        if capacity_deadline is None:
                            wait_for_room = min(_AGENT_CAPACITY_WAIT_SECONDS, deadline - time.time()
                                                - _AGENT_CAPACITY_REPLY_SECONDS)
                            capacity_deadline = time.monotonic() + wait_for_room
                        capacity_left = capacity_deadline - time.monotonic()
                        if capacity_left <= 0:
                            raise SubagentCapacityError("子代理等候交互进程名额超时")
                        timeout = min(timeout, capacity_left)
                    if ticket not in self.waiters:
                        dependency = self._waiter_dependency(ticket)
                        reserved = {kind for item in self.waiters if (kind := self._waiter_dependency(item))}
                        if len(self.waiters) - len(reserved) >= self.max_waiters and (
                            not dependency or dependency in reserved
                        ):
                            raise TimeoutError("交互等待队列已满")
                        self.waiters.append(ticket)
                    self._schedule_reclaim(ticket, capacity, resource_shortage, deadline)
                    self.lock.wait(
                        min(timeout, 0.05) if cancel_event is not None else min(timeout, 0.25)
                    )
            except TuiCapacityError as error:
                raise TimeoutError("交互进程名额或等待期限已耗尽") from error
            finally:
                if (
                    offer is not None
                    and actor_key not in self.sessions
                    and (not offer.submitted or offer.background_id == agent_hint)
                ):
                    offer.claimed = None
                if ticket in self.waiters:
                    self.waiters.remove(ticket)
                    self.lock.notify_all()

    def close(self):
        """取消本账号所有会话，等到子进程确实退出。@return 无。"""
        with self.lock:
            self.closed = True
            self.background_agents.clear()
            self.parked_agents.clear()
            actors = list(self.sessions.values())
            self.lock.notify_all()
        for actor in actors:
            actor.abort()
        for actor in actors:
            if actor.worker:
                actor.worker.join()
            else:
                self._retire(actor)
        self.checkpoints.close()
