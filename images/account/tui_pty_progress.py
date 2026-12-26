"""基于轻量 VT100 虚拟屏幕的受管 CLI 思考进度解析器。

仅在无 BUN_OPTIONS preload 的受管交互式 CLI（如 2.1.354）中旁路只读消费现有 PTY 字节流，
还原 Ink/TUI 局部光标覆写后的 spinner 行，提取 `↓ <N>[k|M] tokens · thinking` 累计计数，
不修改任何 CLI 启动参数、环境变量或出站网络请求。
"""

import codecs
import re
import unicodedata

# 仅匹配官方 Claude Code 交互式思考期间的 spinner 统计行；明确要求 `· thinking` 词边界，
# 避免误命中思考结束后的 `thought for ...` 或普通正文输出阶段。
_THINKING_TOKENS_RE = re.compile(
    r"↓\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*([kKmM])?\s*tokens\s*·\s*thinking\b"
)
# 用于在 text 解析态批量写入连续可打印 ASCII，降低高频正文输出下的逐字符开销。
_ASCII_RUN_RE = re.compile(r"[\x20-\x7e]+")
# 局部覆写数字/缩写期间可能出现在未定界末尾的字符集合，用于拦截非同步半帧拆包（如 25 -> 5|0 误采 55）。
_NUMBER_TAIL_CHARS = frozenset("0123456789.,kKmM")
_MAX_SAFE_TOKENS = (1 << 53) - 1
_MAX_COLS = 512
_MAX_ROWS = 128
# 防止异常截断的同步输出序列（?2026h 缺失配对 ?2026l）或未闭合 OSC/ST 序列永久阻滞解析。
_MAX_SYNC_BYTES = 64 * 1024
_MAX_ESC_BUF = 256
_MAX_OSC_BYTES = 4096


def parse_thinking_tokens_line(line: str) -> int | None:
    """从单行虚拟终端文本中解析思考阶段累计 token 数。

    @param line 已还原布局的单行终端文本。
    @return 合法正整数 token 累计值；未命中或超界返回 None。
    """
    match = _THINKING_TOKENS_RE.search(line)
    if match is None:
        return None
    raw_num = match.group(1).replace(",", "")
    suffix = (match.group(2) or "").lower()
    try:
        value = float(raw_num)
    except ValueError:
        return None
    if suffix == "k":
        value *= 1000.0
    elif suffix == "m":
        value *= 1_000_000.0
    total = int(round(value))
    if not 0 < total <= _MAX_SAFE_TOKENS:
        return None
    return total


def _char_width(ch: str) -> int:
    """估算单个 Unicode 字符在终端网格中占用的列宽。

    @param ch 单个可打印字符。
    @return 0（组合记号）、1（窄字符）或 2（宽字符）。
    """
    if ch < "\x80":
        return 1
    if unicodedata.combining(ch):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


class PtyThinkingScreen:
    """只读追踪 PTY 字符网格与脏行，供无 preload 受管 CLI 旁路提取思考进度。"""

    def __init__(self, rows: int = 32, cols: int = 120):
        """初始化固定尺寸的轻量 VT100 字符网格。

        @param rows PTY 终端行数（对齐 TIOCSWINSZ）。
        @param cols PTY 终端列数（对齐 TIOCSWINSZ，超宽时安全封顶以控制内存）。
        @return 无。
        """
        self.rows = max(1, min(int(rows), _MAX_ROWS))
        self.cols = max(20, min(int(cols), _MAX_COLS))
        self._grid = [[" "] * self.cols for _ in range(self.rows)]
        self._row = 0
        self._col = 0
        self._saved = (0, 0)
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        # 解析态：text / esc / csi / osc / osc_esc / st / st_esc / skip1
        self._state = "text"
        self._buf = ""
        self._osc_bytes = 0
        self._sync_output = False
        self._sync_bytes = 0
        self._dirty_rows: set[int] = set()
        self._pending_num_row: int | None = None
        self._batch_max: int | None = None

    def reset_for_step(self) -> None:
        """在模型步骤或代际切换时清空脏行、未定界状态并抹除网格中残留的旧思考计数行。

        仅清零仍匹配思考计数格式的旧行，保留光标坐标与其余终端布局，
        防止热续复用虚拟屏时新步骤局部刷新同行的动画符号重新命中上一轮累计值。

        @return 无。
        """
        # 抹除所有含 `↓` 的行（覆盖完整思考行及拆包未完成的 `↓ <N> tokens` 半行），
        # 同时保留光标坐标与其余终端布局。
        for row in range(self.rows):
            if "↓" in self.line(row):
                self._grid[row] = [" "] * self.cols
        self._dirty_rows.clear()
        self._pending_num_row = None
        self._sync_output = False
        self._sync_bytes = 0

    def line(self, row: int) -> str:
        """读取指定行当前可见文本。

        @param row 0-based 行号。
        @return 去除右侧尾随空白后的该行文本。
        """
        if not 0 <= row < self.rows:
            return ""
        return "".join(self._grid[row]).rstrip()

    def feed(self, data: bytes) -> int | None:
        """喂入一段原始 PTY 字节流并提取本批最新思考累计 token 数。

        仅扫描本次实际被写入的脏行，并在同步输出帧（DEC ?2026l）闭合及批次结束时采样，
        避免局部光标重绘造成半帧拼字，也防止同批次后续切帧抹掉已闭合的思考计数。

        @param data 从 PTY 主端读取的原始字节片段。
        @return 命中思考 spinner 行时返回本批最大累计 token 整数，否则返回 None。
        """
        if not data:
            return None
        self._batch_max = None
        text = self._decoder.decode(data, final=False)
        pos = 0
        length = len(text)
        while pos < length:
            if self._state == "text":
                match = _ASCII_RUN_RE.match(text, pos)
                if match is not None:
                    segment = match.group(0)
                    self._put_ascii_run(segment)
                    if self._sync_output:
                        self._sync_bytes += len(segment)
                    pos = match.end()
                    continue
            self._consume(text[pos])
            if self._sync_output:
                self._sync_bytes += 1
            pos += 1
        if self._sync_output and self._sync_bytes > _MAX_SYNC_BYTES:
            self._sync_output = False
            self._sync_bytes = 0
        # 非同步输出下若仍处于未闭合转义态则等待后续字节；若刚写完数字字符且未遇定界/控制符则暂缓采样该行。
        if not self._sync_output and self._state == "text" and self._dirty_rows:
            self._record_dirty_sample(defer_row=self._pending_num_row)
        result = self._batch_max
        self._batch_max = None
        return result

    def _record_dirty_sample(self, *, defer_row: int | None = None) -> None:
        """扫描当前脏行并更新本批次观测到的最大思考累计值，未定界行保留待下批复核。"""
        if not self._dirty_rows:
            return
        # 从底部向上优先命中当前活跃 spinner 行，并在扫描后清空已采样脏行避免跨轮复用旧值。
        rows = sorted(self._dirty_rows, reverse=True)
        remaining: set[int] = set()
        found: int | None = None
        for row in rows:
            if row == defer_row:
                remaining.add(row)
                continue
            if found is None:
                parsed = parse_thinking_tokens_line(self.line(row))
                if parsed is not None:
                    found = parsed
        self._dirty_rows = remaining
        if found is not None and (self._batch_max is None or found > self._batch_max):
            self._batch_max = found

    def _put_ascii_run(self, segment: str) -> None:
        """向当前行批量写入纯可打印 ASCII 切片，同时维护宽字符占位与自动换行。"""
        cols = self.cols
        offset = 0
        total = len(segment)
        while offset < total:
            if self._col >= cols:
                self._col = 0
                self._linefeed()
            line = self._grid[self._row]
            col = self._col
            # 若写入起点落在前一个宽字符的右半格占位上，清空其左半格以保持列宽对齐。
            if line[col] == "" and col > 0:
                line[col - 1] = " "
            take = min(cols - col, total - offset)
            end_col = col + take
            line[col:end_col] = list(segment[offset:offset + take])
            if end_col < cols and line[end_col] == "":
                line[end_col] = " "
            self._col = end_col
            self._dirty_rows.add(self._row)
            offset += take
        self._pending_num_row = self._row if segment[-1] in _NUMBER_TAIL_CHARS else None

    def _consume(self, ch: str) -> None:
        state = self._state
        if state == "text":
            if ch == "\x1b":
                self._pending_num_row = None
                self._state = "esc"
                self._buf = ""
            elif ch == "\r":
                self._pending_num_row = None
                self._col = 0
            elif ch == "\n":
                self._pending_num_row = None
                self._linefeed()
            elif ch == "\b":
                self._pending_num_row = None
                if self._col > 0:
                    self._col -= 1
            elif ch == "\t":
                self._pending_num_row = None
                self._col = min(self.cols - 1, (self._col // 8 + 1) * 8)
            elif ch >= " " and ch != "\x7f":
                self._put_char(ch)
            return

        if state == "esc":
            if ch == "[":
                self._state = "csi"
                self._buf = ""
            elif ch == "]":
                self._state = "osc"
                self._osc_bytes = 0
            elif ch in ("P", "_", "^", "X"):
                self._state = "st"
                self._osc_bytes = 0
            elif ch in ("(", ")", "*", "+", "#"):
                self._state = "skip1"
            elif ch == "7":
                self._saved = (self._row, self._col)
                self._state = "text"
            elif ch == "8":
                self._row, self._col = self._saved
                self._clamp_cursor()
                self._state = "text"
            elif ch == "c":
                self._clear_screen()
                self._row = self._col = 0
                self._state = "text"
            elif ch == "M":
                if self._row > 0:
                    self._row -= 1
                self._state = "text"
            else:
                self._state = "text"
            return

        if state == "skip1":
            self._state = "text"
            return

        if state == "csi":
            if ch == "\x1b":
                # 截断 CSI 遇到新 ESC 时立即恢复，避免吞掉下一条有效控制序列。
                self._state = "esc"
                self._buf = ""
                return
            code = ord(ch)
            if 0x40 <= code <= 0x7E:
                self._dispatch_csi(self._buf, ch)
                self._state = "text"
                self._buf = ""
            elif len(self._buf) < _MAX_ESC_BUF:
                self._buf += ch
            else:
                self._state = "text"
                self._buf = ""
            return

        if state == "osc":
            if ch == "\x07":
                self._state = "text"
            elif ch == "\x1b":
                self._state = "osc_esc"
            else:
                self._osc_bytes += 1
                if self._osc_bytes > _MAX_OSC_BYTES:
                    self._state = "text"
            return

        if state == "osc_esc":
            if ch == "\\":
                self._state = "text"
            else:
                # ECMA-48：未闭合 OSC 遇到非 ST 的新 ESC 序列时中止旧串并改按新 ESC 解析。
                self._state = "esc"
                self._buf = ""
                self._consume(ch)
            return

        if state == "st":
            if ch == "\x1b":
                self._state = "st_esc"
            else:
                self._osc_bytes += 1
                if self._osc_bytes > _MAX_OSC_BYTES:
                    self._state = "text"
            return

        if state == "st_esc":
            if ch == "\\":
                self._state = "text"
            else:
                self._state = "esc"
                self._buf = ""
                self._consume(ch)
            return

    def _clamp_cursor(self) -> None:
        self._row = max(0, min(self.rows - 1, self._row))
        self._col = max(0, min(self.cols - 1, self._col))

    def _linefeed(self) -> None:
        if self._row + 1 < self.rows:
            self._row += 1
        else:
            self._grid.pop(0)
            self._grid.append([" "] * self.cols)
            # 整屏上滚一行后同步平移脏行索引，保持坐标对齐。
            self._dirty_rows = {r - 1 for r in self._dirty_rows if r > 0}

    def _put_char(self, ch: str) -> None:
        width = _char_width(ch)
        if width == 0:
            return
        if self._col >= self.cols:
            self._col = 0
            self._linefeed()
        line = self._grid[self._row]
        # 若新字符落在前一个宽字符的右半格占位上，清空其左半格以保持列宽对齐。
        if line[self._col] == "" and self._col > 0:
            line[self._col - 1] = " "
        if width == 2 and self._col + 1 < self.cols:
            if self._col + 2 < self.cols and line[self._col + 2] == "":
                line[self._col + 2] = " "
            line[self._col] = ch
            line[self._col + 1] = ""
            self._col += 2
        else:
            if self._col + 1 < self.cols and line[self._col + 1] == "":
                line[self._col + 1] = " "
            line[self._col] = ch
            self._col += 1
        self._dirty_rows.add(self._row)
        self._pending_num_row = self._row if ch in _NUMBER_TAIL_CHARS else None

    def _clear_screen(self) -> None:
        for r in range(self.rows):
            self._grid[r] = [" "] * self.cols
        self._dirty_rows.clear()
        self._pending_num_row = None

    def _dispatch_csi(self, raw_params: str, cmd: str) -> None:
        private = ""
        if raw_params and raw_params[0] in ("?", ">", "=", "<"):
            private = raw_params[0]
            raw_params = raw_params[1:]

        # 处理 DEC 同步输出帧边界（?2026h 开启，?2026l 结束并即时采样该闭合帧）。
        if private == "?" and cmd in ("h", "l"):
            modes = [p for p in raw_params.split(";") if p]
            if "2026" in modes:
                if cmd == "h":
                    self._sync_output = True
                    self._sync_bytes = 0
                else:
                    self._sync_output = False
                    self._sync_bytes = 0
                    self._record_dirty_sample()
            return
        if private:
            return

        parts = raw_params.split(";") if raw_params else []

        def param(index: int, default: int) -> int:
            if index >= len(parts) or not parts[index]:
                return default
            try:
                val = int(parts[index])
                return default if val <= 0 else val
            except ValueError:
                return default

        def param0(index: int, default: int = 0) -> int:
            if index >= len(parts) or not parts[index]:
                return default
            try:
                return int(parts[index])
            except ValueError:
                return default

        if cmd in ("H", "f"):
            self._row = param(0, 1) - 1
            self._col = param(1, 1) - 1
            self._clamp_cursor()
        elif cmd == "A":
            self._row = max(0, self._row - param(0, 1))
        elif cmd == "B":
            self._row = min(self.rows - 1, self._row + param(0, 1))
        elif cmd == "C":
            self._col = min(self.cols - 1, self._col + param(0, 1))
        elif cmd == "D":
            self._col = max(0, self._col - param(0, 1))
        elif cmd == "E":
            self._row = min(self.rows - 1, self._row + param(0, 1))
            self._col = 0
        elif cmd == "F":
            self._row = max(0, self._row - param(0, 1))
            self._col = 0
        elif cmd == "G":
            self._col = max(0, min(self.cols - 1, param(0, 1) - 1))
        elif cmd == "d":
            self._row = max(0, min(self.rows - 1, param(0, 1) - 1))
        elif cmd == "K":
            mode = param0(0, 0)
            row = self._grid[self._row]
            if mode == 0:
                if self._col < self.cols and row[self._col] == "" and self._col > 0:
                    row[self._col - 1] = " "
                for c in range(self._col, self.cols):
                    row[c] = " "
            elif mode == 1:
                end = min(self._col + 1, self.cols)
                if end < self.cols and row[end] == "":
                    row[end] = " "
                for c in range(0, end):
                    row[c] = " "
            elif mode == 2:
                self._grid[self._row] = [" "] * self.cols
            self._dirty_rows.add(self._row)
        elif cmd == "J":
            mode = param0(0, 0)
            if mode in (2, 3):
                self._clear_screen()
            elif mode == 0:
                for c in range(self._col, self.cols):
                    self._grid[self._row][c] = " "
                for r in range(self._row + 1, self.rows):
                    self._grid[r] = [" "] * self.cols
            elif mode == 1:
                for r in range(0, self._row):
                    self._grid[r] = [" "] * self.cols
                for c in range(0, min(self._col + 1, self.cols)):
                    self._grid[self._row][c] = " "
        elif cmd == "X":
            n = param(0, 1)
            row = self._grid[self._row]
            for c in range(self._col, min(self.cols, self._col + n)):
                row[c] = " "
            self._dirty_rows.add(self._row)
        elif cmd == "P":
            n = param(0, 1)
            row = self._grid[self._row]
            del row[self._col:self._col + n]
            row.extend([" "] * (self.cols - len(row)))
            self._dirty_rows.add(self._row)
        elif cmd == "@":
            n = min(param(0, 1), self.cols - self._col)
            row = self._grid[self._row]
            self._grid[self._row] = (row[:self._col] + [" "] * n + row[self._col:])[:self.cols]
            self._dirty_rows.add(self._row)
        elif cmd == "L":
            n = min(param(0, 1), self.rows - self._row)
            for _ in range(n):
                self._grid.insert(self._row, [" "] * self.cols)
                self._grid.pop()
        elif cmd == "M":
            n = min(param(0, 1), self.rows - self._row)
            for _ in range(n):
                self._grid.pop(self._row)
                self._grid.append([" "] * self.cols)
        elif cmd == "s":
            self._saved = (self._row, self._col)
        elif cmd == "u":
            self._row, self._col = self._saved
            self._clamp_cursor()
