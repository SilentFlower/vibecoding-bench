"""在独立受限短命子进程中将 PDF 渲染为 PNG 页面序列，供 V2 视觉附件通道复用。"""
from __future__ import annotations

import base64
from contextlib import suppress
from dataclasses import dataclass
import io
import os
from pathlib import Path
import resource
import selectors
import signal
import struct
import subprocess
import sys
import time

PDF_MIME = 'application/pdf'
PDF_MAX_DOCUMENTS = 10
PDF_MAX_TOTAL_PAGES = 100
PDF_MAX_OUTPUT_BYTES = 32 * 1024 * 1024
PDF_RENDER_TIMEOUT_SECONDS = 45.0
PDF_RLIMIT_AS_BYTES = 512 * 1024 * 1024
PDF_RLIMIT_CPU_SECONDS = 50
PDF_TRUSTED_SITE = '/opt/v3/python'
PDF_FALLBACK_DPI = 72
PDF_FALLBACK_MAX_EDGE = 896
PNG_SIGNATURE = b'\x89PNG\r\n\x1a\n'
OMITTED_HISTORY_NOTE = f'[已省略：超出单轮 {PDF_MAX_TOTAL_PAGES} 页 PDF 渲染配额]'

if __name__ != '__main__':
    from .contract import InputError


def _select_profile(render_pages: int) -> tuple[int, int]:
    """按计划渲染页数选择三档自适应 DPI 与最大边长。
    @param render_pages 本份 PDF 计划渲染的页数。@return (dpi, max_edge)。
    """
    if render_pages <= 10:
        return 144, 1568
    if render_pages <= 30:
        return 108, 1280
    return 96, 1024


def format_truncation_note(total_pages: int, rendered_pages: int, display_name: str = '',
                           *, max_pages: int = PDF_MAX_TOTAL_PAGES) -> str:
    """构造超页额截断时的显式中文提示，避免模型误以为看到了整份 PDF。
    @param total_pages PDF 原始总页数。@param rendered_pages 实际渲染页数。
    @param display_name 可选文档名。@param max_pages 单轮总页数上限。@return 提示文本。
    """
    label = f'「{display_name}」' if display_name else ''
    return (f'[提示：PDF{label}共 {total_pages} 页，受单轮 {max_pages} 页上限约束仅渲染了第 1–{rendered_pages} 页'
            '为图片附件，其余页面未包含]')


@dataclass(frozen=True)
class RenderedPdf:
    """单份 PDF 渲染展开后的 PNG 列表与元数据。"""

    total_pages: int
    images: list[dict]
    display_name: str = ''
    truncation_note: str = ''

    @property
    def rendered_pages(self) -> int:
        """返回实际渲染生成的 PNG 页数。@return 页数。"""
        return len(self.images)


class PdfBudget:
    """跟踪单轮所有 PDF 的文档数、总页数、PNG 字节与累计渲染超时预算。"""

    def __init__(self, *, max_documents: int = PDF_MAX_DOCUMENTS,
                 max_pages: int = PDF_MAX_TOTAL_PAGES,
                 max_output_bytes: int = PDF_MAX_OUTPUT_BYTES,
                 timeout_seconds: float = PDF_RENDER_TIMEOUT_SECONDS,
                 deadline: float | None = None):
        """初始化单轮 PDF 渲染预算。
        @param max_documents 单轮最多 PDF 文档数。@param max_pages 单轮最多总页数。
        @param max_output_bytes 单轮最多原始 PNG 字节数。@param timeout_seconds 单轮累计渲染超时秒数。
        @param deadline 可选已冻结的单调截止时间。@return 无。
        """
        self.max_documents = max_documents
        self.max_pages = max_pages
        self.max_output_bytes = max_output_bytes
        self.timeout_seconds = timeout_seconds
        # 共享可变容器，使同轮克隆出的停放预算在回落冷导入时继续共用首次冻结的单轮累计截止时间。
        self._deadline_box = [deadline]
        self.docs_used = 0
        self.pages_used = 0
        self.bytes_used = 0

    @property
    def deadline(self) -> float | None:
        """返回已冻结的单轮渲染截止时间，未渲染过时为 None。@return 单调截止时间或空。"""
        return self._deadline_box[0]

    def _freeze_deadline(self) -> float:
        """在单轮首次渲染时冻结累计单调截止时间，多文档与降档重试共享同一窗口。@return 截止时间。"""
        if self._deadline_box[0] is None:
            self._deadline_box[0] = time.monotonic() + self.timeout_seconds
        return self._deadline_box[0]

    def clone(self) -> PdfBudget:
        """复制当前页数/字节余量供可回滚路径（如停放恢复）试算，同时共享同一单轮累计超时截止。@return 预算副本。"""
        copied = PdfBudget(
            max_documents=self.max_documents,
            max_pages=self.max_pages,
            max_output_bytes=self.max_output_bytes,
            timeout_seconds=self.timeout_seconds,
        )
        copied._deadline_box = self._deadline_box
        copied.docs_used = self.docs_used
        copied.pages_used = self.pages_used
        copied.bytes_used = self.bytes_used
        return copied

    @property
    def remaining_pages(self) -> int:
        """返回剩余可用页额。@return 剩余页数。"""
        return max(0, self.max_pages - self.pages_used)

    @property
    def remaining_documents(self) -> int:
        """返回剩余可用文档数。@return 剩余文档数。"""
        return max(0, self.max_documents - self.docs_used)

    @property
    def remaining_bytes(self) -> int:
        """返回剩余可用输出字节数。@return 剩余字节数。"""
        return max(0, self.max_output_bytes - self.bytes_used)

    def can_render_history_pdf(self) -> bool:
        """判断当前是否仍有余量渲染历史 PDF（耗尽时历史 PDF 标记省略而不报错）。@return 是否有余量。"""
        return self.remaining_documents > 0 and self.remaining_pages > 0 and self.remaining_bytes > 0

    def render(self, raw_bytes: bytes, *, field: str = '/body/contents', display_name: str = '',
               until: float | None = None, cancelled=None) -> RenderedPdf:
        """在当前预算内渲染一份 PDF，输出超字节时自动按最低档降档重试一次。
        @param raw_bytes 原始 PDF 字节。@param field 请求字段路径。@param display_name 可选文件名。
        @param until 外层单调截止时间。@param cancelled 取消事件或空。@return 渲染后的 PNG 列表及元数据。
        """
        if not self.can_render_history_pdf():
            raise InputError('pdf_conversion_limit', field=field)
        max_pages = self.remaining_pages
        max_bytes = self.remaining_bytes
        render_deadline = self._freeze_deadline()
        try:
            total_pages, png_list = render_pdf_bytes(
                raw_bytes,
                max_pages=max_pages,
                dpi=0,
                max_edge=0,
                max_output_bytes=max_bytes,
                until=until,
                render_deadline=render_deadline,
                cancelled=cancelled,
                field=field,
            )
        except InputError as error:
            if str(error).partition(':')[0] != 'pdf_conversion_limit' or error.diagnostic_code != 'pdf_output_bytes':
                raise
            # 首档超出剩余字节预算时，沿用同一单轮累计截止时间按 72 DPI / 896px 降档重试该份 PDF 一次。
            try:
                total_pages, png_list = render_pdf_bytes(
                    raw_bytes,
                    max_pages=max_pages,
                    dpi=PDF_FALLBACK_DPI,
                    max_edge=PDF_FALLBACK_MAX_EDGE,
                    max_output_bytes=max_bytes,
                    until=until,
                    render_deadline=render_deadline,
                    cancelled=cancelled,
                    field=field,
                )
            except InputError as retry_error:
                if str(retry_error).partition(':')[0] == 'pdf_conversion_limit':
                    raise InputError('pdf_conversion_limit', field=field) from None
                raise
        total_bytes = sum(len(chunk) for chunk in png_list)
        if not png_list or total_bytes > max_bytes:
            raise InputError('pdf_conversion_limit', field=field)
        self.docs_used += 1
        self.pages_used += len(png_list)
        self.bytes_used += total_bytes
        images = [
            {'type': 'image', 'mimeType': 'image/png', 'data': base64.b64encode(png).decode('ascii')}
            for png in png_list
        ]
        note = (format_truncation_note(total_pages, len(images), display_name, max_pages=self.max_pages)
                if total_pages > len(images) else '')
        return RenderedPdf(total_pages=total_pages, images=images, display_name=display_name, truncation_note=note)


def _kill_process_group(proc: subprocess.Popen) -> None:
    """彻底终止子进程所属进程组并等待收尸，杜绝孤儿或僵尸进程。@param proc 子进程句柄。@return 无。"""
    if proc.poll() is None:
        with suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        with suppress(ProcessLookupError, OSError):
            proc.kill()
    with suppress(OSError):
        proc.wait(timeout=2.0)


def _decode_frames(payload: bytes, max_pages: int, max_output_bytes: int, field: str) -> tuple[int, list[bytes]]:
    """解码子进程 stdout 返回的长度前缀二进制 PNG 帧。
    @param payload 子进程完整 stdout。@param max_pages 允许最大页数。
    @param max_output_bytes 允许最大原始 PNG 字节。@param field 字段路径。@return (总页数, PNG 字节列表)。
    """
    if len(payload) < 8:
        raise InputError('invalid_gemini_media', field=field)
    total_pages, render_count = struct.unpack_from('>II', payload, 0)
    if total_pages < 1 or render_count < 1 or render_count > total_pages or render_count > max_pages:
        raise InputError('invalid_gemini_media', field=field)
    offset = 8
    pages = []
    total_bytes = 0
    for _ in range(render_count):
        if offset + 4 > len(payload):
            raise InputError('invalid_gemini_media', field=field)
        size, = struct.unpack_from('>I', payload, offset)
        offset += 4
        if size < len(PNG_SIGNATURE) or offset + size > len(payload):
            raise InputError('invalid_gemini_media', field=field)
        frame = payload[offset:offset + size]
        if not frame.startswith(PNG_SIGNATURE):
            raise InputError('invalid_gemini_media', field=field)
        total_bytes += size
        if total_bytes > max_output_bytes:
            raise InputError('pdf_conversion_limit', field=field, diagnostic_code='pdf_output_bytes')
        pages.append(frame)
        offset += size
    if offset != len(payload):
        raise InputError('invalid_gemini_media', field=field)
    return total_pages, pages


def _map_worker_error(returncode: int, stderr_bytes: bytes, field: str) -> InputError:
    """将子进程退出码与受控 stderr 标记映射为网关可识别的 InputError。
    @param returncode 子进程退出码。@param stderr_bytes 子进程标准错误输出。
    @param field 字段路径。@return 对应的 InputError 实例。
    """
    text = stderr_bytes.decode('utf-8', 'replace')
    for line in text.splitlines():
        if line.startswith('ERROR:'):
            code = line[len('ERROR:'):].strip()
            if code == 'agy_pdf_renderer_unavailable':
                return InputError('agy_pdf_renderer_unavailable')
            if code == 'pdf_conversion_limit:bytes':
                return InputError('pdf_conversion_limit', field=field, diagnostic_code='pdf_output_bytes')
            if code == 'pdf_conversion_limit':
                return InputError('pdf_conversion_limit', field=field)
            if code == 'invalid_gemini_media':
                return InputError('invalid_gemini_media', field=field)
    # 被信号终止：SIGKILL/SIGXCPU 归因资源超限，SIGSEGV/SIGABRT 等 C 层异常归因损坏 PDF。
    if returncode < 0:
        sig = -returncode
        if sig in (signal.SIGKILL, signal.SIGXCPU):
            return InputError('pdf_conversion_limit', field=field)
        return InputError('invalid_gemini_media', field=field)
    return InputError('invalid_gemini_media', field=field)


def render_pdf_bytes(raw_bytes: bytes, *, max_pages: int = PDF_MAX_TOTAL_PAGES, dpi: int = 0,
                     max_edge: int = 0, max_output_bytes: int = PDF_MAX_OUTPUT_BYTES,
                     until: float | None = None, render_deadline: float | None = None,
                     cancelled=None, field: str = '/body/contents') -> tuple[int, list[bytes]]:
    """以 `python3 -I -B` + `start_new_session=True` 启动独立子进程将 PDF 字节渲染为 PNG 序列。
    @param raw_bytes 原始 PDF 字节。@param max_pages 本次最多渲染页数。
    @param dpi 目标 DPI（0 表示由子进程按页数自动选择三档）。@param max_edge 最大边长（0 表示自动）。
    @param max_output_bytes 本次最大原始 PNG 字节数。@param until 外层请求截止时间或空。
    @param render_deadline 可选单轮共享累计渲染截止时间。@param cancelled 取消事件或空。
    @param field 错误报告字段路径。@return (原始总页数, PNG 字节列表)。
    """
    if not raw_bytes or not raw_bytes.startswith(b'%PDF-'):
        raise InputError('invalid_gemini_media', field=field)
    if max_pages < 1 or max_output_bytes < 1:
        raise InputError('pdf_conversion_limit', field=field)
    if cancelled is not None and cancelled.is_set():
        raise InputError('request_cancelled')
    now = time.monotonic()
    if until is not None and now >= until:
        raise InputError('request_deadline_exceeded')
    limit_deadline = render_deadline if render_deadline is not None else (now + PDF_RENDER_TIMEOUT_SECONDS)
    if now >= limit_deadline:
        raise InputError('pdf_conversion_limit', field=field)
    effective_deadline = min(until, limit_deadline) if until is not None else limit_deadline

    script_path = str(Path(__file__).resolve())
    command = [
        sys.executable, '-I', '-B', script_path,
        str(max_pages), str(dpi), str(max_edge), str(max_output_bytes),
    ]
    # 严禁在多线程监督器内使用 preexec_fn（防 fork 锁死锁）；资源上限由子进程入口自行设置。
    proc = subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    stdout_limit = max_output_bytes + 8 + 4 * max_pages + 4096
    stderr_limit = 4096
    stdout_buf = bytearray()
    stderr_buf = bytearray()
    in_view = memoryview(raw_bytes)
    in_offset = 0
    selector = selectors.DefaultSelector()
    try:
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            os.set_blocking(stream.fileno(), False)
        selector.register(proc.stdin, selectors.EVENT_WRITE, 'stdin')
        selector.register(proc.stdout, selectors.EVENT_READ, 'stdout')
        selector.register(proc.stderr, selectors.EVENT_READ, 'stderr')

        while selector.get_map():
            if cancelled is not None and cancelled.is_set():
                raise InputError('request_cancelled')
            now = time.monotonic()
            if now >= effective_deadline:
                if until is not None and now >= until:
                    raise InputError('request_deadline_exceeded')
                raise InputError('pdf_conversion_limit', field=field)
            wait = min(0.05, max(0.0, effective_deadline - now))
            for key, _ in selector.select(timeout=wait):
                tag = key.data
                if tag == 'stdin':
                    if in_offset < len(in_view):
                        try:
                            written = os.write(key.fd, in_view[in_offset:in_offset + 65536])
                        except BlockingIOError:
                            continue
                        except BrokenPipeError:
                            selector.unregister(proc.stdin)
                            with suppress(OSError):
                                proc.stdin.close()
                            continue
                        if written > 0:
                            in_offset += written
                    if in_offset >= len(in_view):
                        selector.unregister(proc.stdin)
                        with suppress(OSError):
                            proc.stdin.close()
                elif tag == 'stdout':
                    try:
                        chunk = os.read(key.fd, 65536)
                    except BlockingIOError:
                        continue
                    except OSError:
                        chunk = b''
                    if not chunk:
                        selector.unregister(proc.stdout)
                        with suppress(OSError):
                            proc.stdout.close()
                    else:
                        stdout_buf.extend(chunk)
                        if len(stdout_buf) > stdout_limit:
                            raise InputError('pdf_conversion_limit', field=field, diagnostic_code='pdf_output_bytes')
                elif tag == 'stderr':
                    try:
                        chunk = os.read(key.fd, 4096)
                    except BlockingIOError:
                        continue
                    except OSError:
                        chunk = b''
                    if not chunk:
                        selector.unregister(proc.stderr)
                        with suppress(OSError):
                            proc.stderr.close()
                    elif len(stderr_buf) < stderr_limit:
                        stderr_buf.extend(chunk[:stderr_limit - len(stderr_buf)])

        while proc.poll() is None:
            if cancelled is not None and cancelled.is_set():
                raise InputError('request_cancelled')
            now = time.monotonic()
            if now >= effective_deadline:
                if until is not None and now >= until:
                    raise InputError('request_deadline_exceeded')
                raise InputError('pdf_conversion_limit', field=field)
            with suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=min(0.05, max(0.0, effective_deadline - now)))
        if proc.returncode != 0:
            raise _map_worker_error(proc.returncode, bytes(stderr_buf), field)
        return _decode_frames(bytes(stdout_buf), max_pages, max_output_bytes, field)
    finally:
        with suppress(OSError):
            selector.close()
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                with suppress(OSError):
                    stream.close()
        _kill_process_group(proc)


def format_media_labels(spans: list[tuple[int, int, str]], *, offset: int = 0) -> dict[str, str]:
    """按实际合并后的前置历史附件偏移，将相对序号范围映射为全局 1-based 附件名称字典。
    @param spans 当前轮展开后的 (start, end, display_name) 列表。@param offset 前置历史或停放尾批图片数。
    @return 全局 1-based 序号范围到文件名的映射字典。
    """
    labels = {}
    for start, end, display_name in spans:
        global_start = start + offset
        global_end = end + offset
        key = str(global_start) if global_start == global_end else f'{global_start}-{global_end}'
        labels[key] = display_name
    return labels


def expand_current_media(items: list[dict], budget: PdfBudget, *,
                         until: float | None = None, cancelled=None) -> tuple[list[dict], list[tuple[int, int, str]], list[str]]:
    """按原顺序将当前轮附件列表中的 PDF 渲染展开为 PNG，并保留相对 1-based 名称范围供合并历史后统一加偏移。
    @param items submit() 阶段轻校验后的图片与 PDF 混合列表。@param budget 单轮共享 PDF 预算。
    @param until 外层单调截止时间。@param cancelled 取消事件或空。
    @return (纯 PNG/图片列表, 相对 (start, end, displayName) 列表, 截断提示列表)。
    """
    expanded = []
    label_spans = []
    notes = []
    for item in items:
        if item.get('type') != 'pdf':
            expanded.append(item)
            if 'displayName' in item:
                pos = len(expanded)
                label_spans.append((pos, pos, item['displayName']))
            continue
        raw_bytes = base64.b64decode(item['data'], validate=True)
        display_name = item.get('displayName', '')
        rendered = budget.render(
            raw_bytes,
            field=item.get('field', '/body/contents'),
            display_name=display_name,
            until=until,
            cancelled=cancelled,
        )
        start = len(expanded) + 1
        expanded.extend(rendered.images)
        end = len(expanded)
        if display_name:
            label_spans.append((start, end, display_name))
        if rendered.truncation_note:
            notes.append(rendered.truncation_note)
    return expanded, label_spans, notes


def _apply_worker_rlimits() -> None:
    """在子进程内部设置地址空间与 CPU 时间上限，避免多线程父进程使用 preexec_fn。@return 无。"""
    for kind, target in (
        (resource.RLIMIT_AS, PDF_RLIMIT_AS_BYTES),
        (resource.RLIMIT_CPU, PDF_RLIMIT_CPU_SECONDS),
    ):
        with suppress(OSError, ValueError):
            soft, hard = resource.getrlimit(kind)
            new_hard = target if hard == resource.RLIM_INFINITY else min(target, hard)
            new_soft = min(new_hard, target if soft == resource.RLIM_INFINITY else min(target, soft))
            if new_soft > 0:
                resource.setrlimit(kind, (new_soft, new_hard))


def _inject_trusted_site() -> None:
    """在 `python3 -I` 忽略 PYTHONPATH 的前提下显式注入账号镜像受信依赖目录。@return 无。"""
    if (os.path.isdir(PDF_TRUSTED_SITE) and not os.path.islink(PDF_TRUSTED_SITE)
            and PDF_TRUSTED_SITE not in sys.path):
        sys.path.append(PDF_TRUSTED_SITE)


def _worker_main(argv: list[str]) -> int:
    """短命隔离渲染子进程入口。@param argv 命令行参数 [max_pages, dpi, max_edge, max_output_bytes]。@return 退出码。"""
    if len(argv) != 4:
        sys.stderr.write('ERROR:invalid_gemini_media\n')
        return 3
    try:
        max_pages = int(argv[0])
        dpi = int(argv[1])
        max_edge = int(argv[2])
        max_output_bytes = int(argv[3])
    except ValueError:
        sys.stderr.write('ERROR:invalid_gemini_media\n')
        return 3
    if max_pages < 1 or max_output_bytes < 1:
        sys.stderr.write('ERROR:pdf_conversion_limit\n')
        return 4

    _inject_trusted_site()
    _apply_worker_rlimits()
    try:
        import pypdfium2 as pdfium
        from PIL import Image  # noqa: F401
    except (ImportError, OSError):
        sys.stderr.write('ERROR:agy_pdf_renderer_unavailable\n')
        return 2

    raw = sys.stdin.buffer.read()
    if not raw or not raw.startswith(b'%PDF-'):
        sys.stderr.write('ERROR:invalid_gemini_media\n')
        return 3

    pdf = None
    try:
        pdf = pdfium.PdfDocument(raw)
        total_pages = len(pdf)
        if total_pages < 1:
            sys.stderr.write('ERROR:invalid_gemini_media\n')
            return 3
        render_count = min(total_pages, max_pages)
        effective_dpi, effective_max_edge = (
            (dpi, max_edge) if dpi > 0 and max_edge > 0 else _select_profile(render_count)
        )
        out = sys.stdout.buffer
        out.write(struct.pack('>II', total_pages, render_count))
        out.flush()
        total_bytes = 0
        for index in range(render_count):
            page = pdf[index]
            bitmap = None
            pil_image = None
            try:
                width_pt, height_pt = page.get_size()
                longest = max(float(width_pt), float(height_pt))
                if width_pt <= 0 or height_pt <= 0 or longest <= 0:
                    sys.stderr.write('ERROR:invalid_gemini_media\n')
                    return 3
                scale = min(effective_dpi / 72.0, effective_max_edge / longest)
                if scale <= 0:
                    scale = 1.0 / longest
                bitmap = page.render(scale=scale, rotation=0)
                pil_image = bitmap.to_pil()
                if pil_image.mode != 'RGB':
                    converted = pil_image.convert('RGB')
                    pil_image.close()
                    pil_image = converted
                buf = io.BytesIO()
                pil_image.save(buf, format='PNG')
                png_bytes = buf.getvalue()
            finally:
                if pil_image is not None:
                    with suppress(Exception):
                        pil_image.close()
                if bitmap is not None:
                    with suppress(Exception):
                        bitmap.close()
                with suppress(Exception):
                    page.close()
            total_bytes += len(png_bytes)
            if total_bytes > max_output_bytes:
                sys.stderr.write('ERROR:pdf_conversion_limit:bytes\n')
                return 4
            out.write(struct.pack('>I', len(png_bytes)))
            out.write(png_bytes)
            out.flush()
        return 0
    except MemoryError:
        sys.stderr.write('ERROR:pdf_conversion_limit\n')
        return 4
    except Exception:
        sys.stderr.write('ERROR:invalid_gemini_media\n')
        return 3
    finally:
        if pdf is not None:
            with suppress(Exception):
                pdf.close()


if __name__ == '__main__':
    raise SystemExit(_worker_main(sys.argv[1:]))
