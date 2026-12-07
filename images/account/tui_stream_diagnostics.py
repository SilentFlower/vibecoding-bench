"""按同一次预留与实际模型许可汇总直发流的边界进度。"""

from contextlib import ExitStack, suppress
import json
import sys
from time import time_ns

from tui_workspace_launch import _owned_dir, _owned_file


# 快照只交换固定的私有控制字段，沿用事件源的 4 KiB 控制帧预算。
_SNAPSHOT_LIMIT = 4096
_RAW_COUNTS = ("sampled_at_ms", "read_started_at_ms", "last_read_at_ms", "bytes_read",
               "last_ping_at_ms", "last_event_at_ms", "tool_blocks_opened", "tool_blocks_closed",
               "input_deltas", "input_bytes", "message_stop_at_ms", "ended_at_ms")
_RAW_VALUES = {
    "last_event": ("message_start", "content_block_start", "content_block_delta", "content_block_stop",
                   "message_delta", "message_stop", "error", "other"),
    "end": ("eof", "read_error", "cancelled"),
    "read_state": ("waiting", "returned"),
}
_CALLBACK_TIMES = ("sampled_at_ms", "iterator_wait_at_ms", "iterator_returned_at_ms", "chunk_sent_at_ms",
                   "chunk_ack_at_ms", "end_sent_at_ms", "end_ack_at_ms")
_CALLBACK_VALUES = {
    "phase": ("iterator_wait", "iterator_error", "chunk_returned", "chunk_wait", "chunk_ack", "end_wait", "end_ack"),
    "last_chunk": ("text", "tool", "input", "thinking", "stop", "other"),
}


def _snapshot(directory, name, owner, numbers, values):
    if directory is None:
        return None
    try:
        with ExitStack() as stack:
            fd = _owned_dir(stack, directory)
            with _owned_file(fd, name) as source:
                raw = source.read(_SNAPSHOT_LIMIT + 1)
        if len(raw) > _SNAPSHOT_LIMIT:
            return None
        record = json.loads(raw)
        if not isinstance(record, dict) or any(
                type(record.get(key)) is not type(value) or record[key] != value
                for key, value in owner.items()):
            return None
    except (OSError, ValueError, RecursionError):
        return None
    clean = {k: v for k in numbers if type(v := record.get(k)) is int and 0 <= v < (1 << 53)}
    clean.update({k: record[k] for k, known in values.items() if record.get(k) in known})
    return clean or None


class StreamDiagnostics:
    """保存本轮的结构化进度，结束时合并已核对的两份 CLI 快照。"""

    def __init__(self, control_id):
        """建立本轮旁路状态。@param control_id 已核对的原生控制轮。@return 无。"""
        self.control_id = control_id
        self.permitted_at_ms = None
        self.step = None
        self.pid = None
        self.read_scope = None
        self.repair_id = None
        self.request_id = None
        self.tunnel = None
        self.failure = None
        self.response_at_ms = None
        self.http_status = None
        self.end_accepted_at_ms = None

    def permit(self, step, pid, read_scope, repair_id=None):
        """各次实际模型许可分别关联原始读取。@param step 已认领步骤。@param pid 源进程。
        @param read_scope 本次原始字节读许可编号。@param repair_id 已获准的签名修复尝试。@return 无。
        """
        self.step, self.pid, self.read_scope, self.repair_id = step, pid, read_scope, repair_id
        self.permitted_at_ms = time_ns() // 1_000_000
        self.tunnel = self.request_id = self.response_at_ms = self.http_status = self.end_accepted_at_ms = None

    def emit(self, handle, direct, source_end):
        """归还原预留前合并同轮证据。@param handle 本轮发送认领。@param direct 同一原生执行器。
        @param source_end 事件源提交收尾状态。@return 无。
        """
        directory = direct.opening_path.parent if direct.opening_path is not None else None
        raw = None
        if self.request_id is not None and self.read_scope is not None:
            raw = _snapshot(directory, "flower-stream-read.json", {
                "scope": self.read_scope, "pid": self.pid, "request": self.request_id,
            }, _RAW_COUNTS, _RAW_VALUES)
        callback = None
        step = self.step or handle.actor.step
        if step is not None and step.native is not None:
            callback = _snapshot(directory, "flower-stream-callback.json", {
                "id": self.control_id, "turn": step.native[0], "step": step.native[1],
                "retrying": self.repair_id is not None,
            }, _CALLBACK_TIMES, _CALLBACK_VALUES)
        # 复制每一层的标量快照。CONNECT 线程可能刚开始退出或正在转发最后一批字节。
        tunnel = self.tunnel.copy() if self.tunnel is not None else None
        if tunnel is not None:
            for direction in ("to_cli", "to_proxy"):
                if direction in tunnel:
                    tunnel[direction] = tunnel[direction].copy()
        reservation = handle.reservation
        record = {name: reservation[name] for name in ("account_id", "environment_id", "generation", "reservation_id")}
        record.update(event="tui_v2_stream_diagnostics", attempt_id=self.repair_id or record["reservation_id"],
                      upstream_request_id=self.request_id, cli_version="2.1.293",
                      step=step.native[1] if step is not None and step.native is not None else None,
                      completed=handle.completed, source_end=source_end, failure=self.failure,
                      observed_at_ms=time_ns() // 1_000_000, model_permitted_at_ms=self.permitted_at_ms,
                      response_at_ms=self.response_at_ms, http_status=self.http_status,
                      end_accepted_at_ms=self.end_accepted_at_ms, raw=raw, callback=callback, tunnel=tunnel)
        with suppress(OSError):
            print(json.dumps(record, separators=(",", ":")), file=sys.stderr, flush=True)
