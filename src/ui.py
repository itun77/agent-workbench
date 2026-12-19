import io
import os
import re
import shutil
import sys
import threading
import time
import unicodedata
from datetime import datetime

if os.name == "nt":
    import ctypes
    import msvcrt

ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")

RESET = "\x1b[0m"
BOLD = "\x1b[1m"
DIM = "\x1b[2m"
RED = "\x1b[31m"
GREEN = "\x1b[32m"
YELLOW = "\x1b[33m"
CYAN = "\x1b[36m"
CLEAR_LINE_TAIL = "\x1b[K"

ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004

BRAILLE_FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")
ASCII_FRAMES = ("|", "/", "-", "\\")
STATUS_ICONS = ("✓", "✗", "!", ">")
SUBLINE_INDENT = " " * 11


def format_duration(sec):
    """格式化步骤耗时：10 秒内保留 1 位小数，60 秒起转为分秒/时分秒。"""
    sec = max(0.0, float(sec))
    if sec < 9.95:
        return f"{sec:.1f}s"
    total = round(sec)
    if total < 60:
        return f"{total}s"
    minutes, seconds = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m{seconds:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m{seconds:02d}s"


def _spinner_frames(env=None):
    env = os.environ if env is None else env
    if os.name != "nt" or env.get("WT_SESSION") or env.get("TERM_PROGRAM"):
        return BRAILLE_FRAMES
    return ASCII_FRAMES


def _enable_windows_vt(stream):
    if os.name != "nt":
        return True
    try:
        fd = stream.fileno()
        handle = msvcrt.get_osfhandle(fd)
    except (AttributeError, io.UnsupportedOperation, OSError, ValueError):
        return False
    if handle in (-1, 0):
        return False
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetConsoleMode.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    kernel32.GetConsoleMode.restype = ctypes.c_int
    kernel32.SetConsoleMode.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel32.SetConsoleMode.restype = ctypes.c_int
    mode = ctypes.c_uint32()
    raw_handle = ctypes.c_void_p(handle)
    if not kernel32.GetConsoleMode(raw_handle, ctypes.byref(mode)):
        return False
    if mode.value & ENABLE_VIRTUAL_TERMINAL_PROCESSING:
        return True
    return bool(kernel32.SetConsoleMode(raw_handle, mode.value | ENABLE_VIRTUAL_TERMINAL_PROCESSING))


def can_encode(stream, chars):
    encoding = getattr(stream, "encoding", None) or sys.getdefaultencoding()
    try:
        "".join(chars).encode(encoding)
    except (UnicodeEncodeError, LookupError):
        return False
    return True


def detect_interactive(stream, *, env=None, vt_checker=None, frames=None):
    env = os.environ if env is None else env
    isatty = getattr(stream, "isatty", None)
    if not callable(isatty):
        return False
    try:
        if not isatty():
            return False
    except (OSError, ValueError):
        return False
    # 遵循 no-color.org 规范：仅当 NO_COLOR 为非空字符串时禁用。
    if env.get("NO_COLOR", "") != "":
        return False
    if env.get("TERM", "").strip().lower() == "dumb":
        return False
    checker = _enable_windows_vt if vt_checker is None else vt_checker
    if not checker(stream):
        return False
    chosen_frames = _spinner_frames(env) if frames is None else frames
    if not can_encode(stream, (*STATUS_ICONS, *chosen_frames)):
        return False
    return True


def char_width(ch):
    if ord(ch) < 32 or ord(ch) == 127 or unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def display_width(text):
    return sum(char_width(ch) for ch in ANSI_RE.sub("", text))


def truncate_plain(text, max_width):
    if max_width <= 0:
        return ""
    if display_width(text) <= max_width:
        return text
    suffix = "..." if max_width >= 4 else ""
    limit = max_width - len(suffix)
    out = []
    used = 0
    for ch in text:
        w = char_width(ch)
        if used + w > limit:
            break
        out.append(ch)
        used += w
    return "".join(out) + suffix


def status_style(status):
    """按 engine.py 实际状态与 paused 事件返回 (图标, ANSI 颜色码)。"""
    if status in ("OK", "PASS"):
        return "✓", GREEN
    if (status in ("REJECT", "MUTATED", "PARSE_FAILED")
            or status == "FAIL" or status.startswith("FAIL ")):
        return "✗", RED
    if (status in ("PAUSED", "BLOCKED", "NO_CHANGES", "INCONCLUSIVE", "NOT_REPRODUCED", "TIMEOUT")
            or status.startswith("PAUSED ")):
        return "!", YELLOW
    if status == "WAITING_MANUAL":
        return ">", CYAN
    return "", ""


class Progress:
    """将 Engine 进度事件格式化为精简单行输出，在交互终端提供颜色与 Spinner。"""

    def __init__(self, stream=None, clock=None, *, interactive=None,
                 monotonic=None, interval=0.1, columns=None, env=None, vt_checker=None):
        self.stream = stream
        self.clock = clock or (lambda: datetime.now().strftime("%H:%M:%S"))
        self.open = False
        self.has_output = False
        self._interactive_override = interactive
        self._monotonic = time.monotonic if monotonic is None else monotonic
        self._interval = interval
        self._columns_override = columns
        self._env = env
        self._vt_checker = vt_checker
        self._frames = _spinner_frames(env)
        self._cached_stream_id = None
        self._cached_interactive = False
        self._lock = threading.Lock()
        self._stop = None
        self._thread = None
        self._active_ts = ""
        self._active_label = ""
        self._active_interactive = False

    def _stream(self):
        return sys.stdout if self.stream is None else self.stream

    def _is_interactive(self, stream):
        if self._interactive_override is not None:
            return bool(self._interactive_override)
        stream_id = id(stream)
        if self._cached_stream_id != stream_id:
            self._cached_stream_id = stream_id
            self._cached_interactive = detect_interactive(
                stream, env=self._env, vt_checker=self._vt_checker, frames=self._frames
            )
        return self._cached_interactive

    def _columns(self):
        if self._columns_override is not None:
            return self._columns_override() if callable(self._columns_override) else int(self._columns_override)
        return shutil.get_terminal_size(fallback=(80, 24)).columns

    def _write_raw(self, stream, text):
        self.has_output = True
        stream.write(text)
        stream.flush()

    def _write(self, text):
        self._write_raw(self._stream(), text)

    def _fmt_sec(self, sec):
        return format_duration(sec)

    def _fmt_elapsed(self, sec):
        total = max(0, int(sec))
        if total < 60:
            return f"{total}s"
        minutes, seconds = divmod(total, 60)
        if minutes < 60:
            return f"{minutes}m{seconds:02d}s"
        hours, minutes = divmod(minutes, 60)
        return f"{hours}h{minutes:02d}m{seconds:02d}s"

    def _write_subline(self, stream, text, interactive):
        clean = " ".join(str(text).split())
        if not clean:
            return
        if interactive:
            budget = max(self._columns() - len(SUBLINE_INDENT) - 1, 10)
            shown = truncate_plain(clean, budget)
            self._write_raw(stream, f"{SUBLINE_INDENT}{DIM}{shown}{RESET}\n")
        else:
            self._write_raw(stream, f"{SUBLINE_INDENT}{clean}\n")

    def _step_label(self, e):
        step = e["step"]
        prefix = f"r{e['round']} " if e.get("round") is not None else ""
        if step in ("TEST", "CONTROL", "FINAL"):
            name = "TEST" if step == "FINAL" else step
            return f"{prefix}{name} {e['suite']}"
        target = e.get("runner") or ""
        if e.get("model"):
            target = f"{target}/{e['model']}" if target else e["model"]
        return f"{prefix}{step} {target}".rstrip()

    def _format_spinner_line(self, ts, label, elapsed_sec, frame_idx):
        frame = self._frames[frame_idx % len(self._frames)]
        elapsed = f"({self._fmt_elapsed(elapsed_sec)})"
        # 严格小于终端列宽（至少预留 1 列），避免自动折行导致 \r 刷新留下残影。
        budget = max(self._columns() - 1, 1)
        fixed_width = display_width(ts) + 1 + display_width(frame) + 1 + 1 + display_width(elapsed)
        label_budget = budget - fixed_width
        if label_budget >= 1:
            shown_label = truncate_plain(label, label_budget)
            return (f"\r{DIM}{ts}{RESET} {CYAN}{frame}{RESET} {shown_label} "
                    f"{DIM}{elapsed}{RESET}{CLEAR_LINE_TAIL}")
        compact = truncate_plain(f"{frame} {elapsed} {label}", budget)
        return f"\r{CYAN}{compact}{RESET}{CLEAR_LINE_TAIL}"

    def _format_final_step(self, ts, label, status, sec=None):
        icon, color = status_style(status)
        if color:
            lead = f"{color}{icon}{RESET}"
            styled_status = f"{color}{status}{RESET}"
        else:
            lead = " "
            styled_status = status
        if sec is None or (status == "WAITING_MANUAL" and not sec):
            dur_part = ""
        else:
            dur_part = f" {DIM}({self._fmt_sec(sec)}){RESET}"
        return f"{DIM}{ts}{RESET} {lead} {label} {DIM}...{RESET} {styled_status}{dur_part}"

    def _stop_spinner(self):
        with self._lock:
            stop, thread = self._stop, self._thread
            self._stop = None
            self._thread = None
            if stop is not None:
                stop.set()
        if thread is not None and thread is not threading.current_thread() and thread.ident is not None:
            thread.join()

    def _spin_loop(self, stream, ts, label, started, stop):
        index = 1
        while not stop.wait(self._interval):
            with self._lock:
                if stop.is_set() or not self.open:
                    break
                line = self._format_spinner_line(ts, label, self._monotonic() - started, index)
                try:
                    self._write_raw(stream, line)
                except (OSError, ValueError):
                    break
            index += 1

    def _start_spinner(self, stream, ts, label):
        stop = threading.Event()
        started = self._monotonic()
        started_thread = None
        try:
            with self._lock:
                self.open = True
                self._active_ts = ts
                self._active_label = label
                self._active_interactive = True
                self._stop = stop
                thread = threading.Thread(
                    target=self._spin_loop,
                    args=(stream, ts, label, started, stop),
                    daemon=True,
                    name="wb-progress-spinner",
                )
                try:
                    thread.start()
                except (RuntimeError, OSError):
                    # 线程启动失败时不得中断已进入 in_flight 的引擎步骤，降级为纯文本输出。
                    self._stop = None
                    self._thread = None
                    self._active_interactive = False
                    self._write_raw(stream, f"{ts}   {label} ... ")
                    return
                started_thread = thread
                self._thread = thread
                self._write_raw(stream, self._format_spinner_line(ts, label, 0.0, 0))
        except Exception:
            if started_thread is not None:
                with self._lock:
                    stop.set()
                    self._stop = None
                    self._thread = None
                    self.open = False
                    self._active_ts = ""
                    self._active_label = ""
                    self._active_interactive = False
                started_thread.join()
            raise

    def close(self):
        self._stop_spinner()
        with self._lock:
            if self.open:
                stream = self._stream()
                suffix = f"{RESET}\n" if self._active_interactive else "\n"
                self.open = False
                self._active_ts = ""
                self._active_label = ""
                self._active_interactive = False
                self._write_raw(stream, suffix)

    def __call__(self, e):
        kind = e["kind"]
        ts = self.clock()
        stream = self._stream()
        interactive = self._is_interactive(stream)
        if kind == "task_start":
            self.close()
            if interactive:
                self._write_raw(stream, f"{DIM}{ts}{RESET} {BOLD}[{e['index']}/{e['total']}] "
                                f"{e['task']} {e['title']}{RESET}\n")
            else:
                self._write_raw(stream, f"{ts} [{e['index']}/{e['total']}] {e['task']} {e['title']}\n")
        elif kind == "final_start":
            self.close()
            if interactive:
                self._write_raw(stream, f"{DIM}{ts}{RESET} {BOLD}FINAL{RESET}\n")
            else:
                self._write_raw(stream, f"{ts} FINAL\n")
        elif kind == "step_start":
            self.close()
            label = self._step_label(e)
            if interactive:
                self._start_spinner(stream, ts, label)
            else:
                with self._lock:
                    self._write_raw(stream, f"{ts}   {label} ... ")
                    self.open = True
                    self._active_ts = ts
                    self._active_label = label
                    self._active_interactive = False
        elif kind == "step_end":
            self._stop_spinner()
            status = e["status"]
            sec = e.get("duration_sec")
            label = self._step_label(e)
            summary = e.get("summary")
            with self._lock:
                if self.open:
                    use_interactive = self._active_interactive
                    if use_interactive:
                        line = self._format_final_step(self._active_ts, self._active_label, status, sec)
                        self._write_raw(stream, f"\r{line}{CLEAR_LINE_TAIL}\n")
                    else:
                        tail = status if (status == "WAITING_MANUAL" and not sec) else (
                            f"{status} ({self._fmt_sec(sec)})" if sec is not None else status)
                        self._write_raw(stream, f"{tail}\n")
                    self.open = False
                    self._active_ts = ""
                    self._active_label = ""
                    self._active_interactive = False
                else:
                    use_interactive = interactive
                    if use_interactive:
                        line = self._format_final_step(ts, label, status, sec)
                        self._write_raw(stream, f"{line}\n")
                    else:
                        tail = status if (status == "WAITING_MANUAL" and not sec) else (
                            f"{status} ({self._fmt_sec(sec)})" if sec is not None else status)
                        self._write_raw(stream, f"{ts}   {label} ... {tail}\n")
                if summary:
                    self._write_subline(stream, summary, use_interactive)
        elif kind == "note":
            self.close()
            with self._lock:
                self._write_subline(stream, e.get("text", ""), interactive)
        elif kind == "paused":
            self._stop_spinner()
            with self._lock:
                if self.open:
                    status = f"PAUSED ({e['reason']})"
                    if self._active_interactive:
                        line = self._format_final_step(self._active_ts, self._active_label, status)
                        self._write_raw(stream, f"\r{line}{CLEAR_LINE_TAIL}\n")
                    else:
                        self._write_raw(stream, f"{status}\n")
                    self.open = False
                    self._active_ts = ""
                    self._active_label = ""
                    self._active_interactive = False
