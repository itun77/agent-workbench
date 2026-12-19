import io
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from src import ui
from src.cli import Progress as CLIProgress


RUN_ID = "20260101-001"


class FakeTTY(io.StringIO):
    """可控的伪交互流，用于离线验证 TTY、编码与线程输出。"""

    def __init__(self, *, tty=True, encoding="utf-8"):
        super().__init__()
        self._tty = tty
        self._encoding = encoding

    def isatty(self):
        return self._tty

    @property
    def encoding(self):
        return self._encoding


class UICapabilityTests(unittest.TestCase):
    def test_detect_interactive_fallbacks(self):
        tty = FakeTTY(tty=True, encoding="utf-8")
        # 正常 TTY 且 VT 可用时启用交互模式
        self.assertTrue(ui.detect_interactive(tty, env={}, vt_checker=lambda _: True))
        # NO_COLOR="" 按 no-color.org 规范不禁用；非空才禁用
        self.assertTrue(ui.detect_interactive(tty, env={"NO_COLOR": ""}, vt_checker=lambda _: True))
        self.assertFalse(ui.detect_interactive(tty, env={"NO_COLOR": "1"}, vt_checker=lambda _: True))
        # TERM=dumb 禁用
        self.assertFalse(ui.detect_interactive(tty, env={"TERM": "dumb"}, vt_checker=lambda _: True))
        self.assertFalse(ui.detect_interactive(tty, env={"TERM": "DUMB"}, vt_checker=lambda _: True))
        # 非 TTY 禁用
        self.assertFalse(ui.detect_interactive(FakeTTY(tty=False), env={}, vt_checker=lambda _: True))
        self.assertFalse(ui.detect_interactive(io.StringIO(), env={}, vt_checker=lambda _: True))
        # Windows VT 不可用时禁用
        self.assertFalse(ui.detect_interactive(tty, env={}, vt_checker=lambda _: False))
        # 编码无法表示图标或帧时降级纯文本
        self.assertFalse(ui.detect_interactive(FakeTTY(tty=True, encoding="ascii"), env={}, vt_checker=lambda _: True))
        self.assertFalse(ui.detect_interactive(FakeTTY(tty=True, encoding="gbk"), env={}, vt_checker=lambda _: True))

    def test_fallback_progress_matches_plain_text_and_spawns_no_thread(self):
        buf = FakeTTY(tty=True, encoding="ascii")
        p = ui.Progress(stream=buf, clock=lambda: "12:00:00", env={}, vt_checker=lambda _: True)
        p({"kind": "task_start", "index": 1, "total": 1, "task": "T1", "title": "fix"})
        p({"kind": "step_start", "step": "IMPLEMENT", "round": 1, "runner": "codex_cli", "model": "gpt-5.4"})
        self.assertIsNone(p._thread)
        p({"kind": "step_end", "step": "IMPLEMENT", "round": 1, "runner": "codex_cli", "model": "gpt-5.4",
           "status": "OK", "duration_sec": 3.2})
        p.close()
        self.assertNotIn("\x1b[", buf.getvalue())
        self.assertEqual(buf.getvalue().splitlines(), [
            "12:00:00 [1/1] T1 fix",
            "12:00:00   r1 IMPLEMENT codex_cli/gpt-5.4 ... OK (3.2s)",
        ])


class UIFormattingTests(unittest.TestCase):
    def test_status_color_mapping_matches_engine_statuses(self):
        cases = [
            ("OK", "✓", ui.GREEN),
            ("PASS", "✓", ui.GREEN),
            ("FAIL (quota)", "✗", ui.RED),
            ("FAIL (runner_failed)", "✗", ui.RED),
            ("FAIL exit=1", "✗", ui.RED),
            ("FAIL exit=timeout", "✗", ui.RED),
            ("REJECT", "✗", ui.RED),
            ("MUTATED", "✗", ui.RED),
            ("PARSE_FAILED", "✗", ui.RED),
            ("PAUSED", "!", ui.YELLOW),
            ("PAUSED (scope_violation)", "!", ui.YELLOW),
            ("BLOCKED", "!", ui.YELLOW),
            ("NO_CHANGES", "!", ui.YELLOW),
            ("INCONCLUSIVE", "!", ui.YELLOW),
            ("NOT_REPRODUCED", "!", ui.YELLOW),
            ("TIMEOUT", "!", ui.YELLOW),
            ("WAITING_MANUAL", ">", ui.CYAN),
            ("CUSTOM_UNKNOWN", "", ""),
        ]
        for status, icon, color in cases:
            with self.subTest(status=status):
                self.assertEqual(ui.status_style(status), (icon, color))

    def test_interactive_preserves_status_reasons_and_waiting_manual_omits_zero_sec(self):
        buf = io.StringIO()
        p = ui.Progress(stream=buf, clock=lambda: "09:30:00", interactive=True, interval=1.0, columns=100)
        for status, sec in [
            ("OK", 1.2),
            ("FAIL (quota)", 12.6),
            ("FAIL exit=timeout", 60.0),
            ("WAITING_MANUAL", 0),
            ("CUSTOM_STATE", 2.0),
        ]:
            p({"kind": "step_end", "step": "REVIEW", "round": 1, "runner": "codex_cli", "model": "gpt-5.4",
               "status": status, "duration_sec": sec})
        out = buf.getvalue()
        self.assertIn(f"{ui.GREEN}OK{ui.RESET}", out)
        self.assertIn(f"{ui.RED}FAIL (quota){ui.RESET}", out)
        self.assertIn(f"{ui.RED}FAIL exit=timeout{ui.RESET}", out)
        self.assertIn(f"{ui.CYAN}WAITING_MANUAL{ui.RESET}", out)
        self.assertNotIn("WAITING_MANUAL (0.0s)", ui.ANSI_RE.sub("", out))
        self.assertIn("CUSTOM_STATE", out)
        self.assertNotIn(f"{ui.RED}CUSTOM_STATE", out)
        self.assertNotIn(f"{ui.GREEN}CUSTOM_STATE", out)

    def test_display_width_and_narrow_terminal_truncation(self):
        self.assertEqual(ui.display_width(f"{ui.GREEN}中文abc{ui.RESET}"), 7)
        p = ui.Progress(stream=io.StringIO(), clock=lambda: "12:00:00", interactive=True,
                        columns=30, env={"WT_SESSION": "1"})
        long_label = "r1 IMPLEMENT agy_cli/super-long-model-name-中文测试-2026"
        line = p._format_spinner_line("12:00:00", long_label, 125.0, 2)
        self.assertTrue(line.startswith("\r"))
        self.assertTrue(line.endswith(ui.CLEAR_LINE_TAIL))
        self.assertLess(ui.display_width(line.lstrip("\r")), 30)
        self.assertIn("(2m05s)", line)

        # 极窄终端下仍严格小于列宽，且保留旋转符号与计时
        narrow = ui.Progress(stream=io.StringIO(), clock=lambda: "12:00:00", interactive=True,
                             columns=14, env={})
        compact = narrow._format_spinner_line("12:00:00", long_label, 65.0, 1)
        self.assertLess(ui.display_width(compact.lstrip("\r")), 14)
        self.assertIn("(1m05s)", compact)

    def test_format_duration_and_sublines(self):
        self.assertEqual(ui.format_duration(0), "0.0s")
        self.assertEqual(ui.format_duration(3.5), "3.5s")
        self.assertEqual(ui.format_duration(9.96), "10s")
        self.assertEqual(ui.format_duration(39.4), "39s")
        self.assertEqual(ui.format_duration(59.6), "1m00s")
        self.assertEqual(ui.format_duration(63.2), "1m03s")
        self.assertEqual(ui.format_duration(125.0), "2m05s")
        self.assertEqual(ui.format_duration(3661.0), "1h01m01s")

        # 纯文本模式：完整保留摘要与 note，无 ANSI 码，且大秒数转为分秒
        plain = io.StringIO()
        p_plain = ui.Progress(stream=plain, clock=lambda: "12:00:00", interactive=False)
        p_plain({"kind": "step_start", "step": "REVIEW", "round": 1, "runner": "codex_cli", "model": "gpt"})
        p_plain({"kind": "step_end", "step": "REVIEW", "round": 1, "runner": "codex_cli", "model": "gpt",
                 "status": "BLOCKED", "duration_sec": 65.0, "summary": "第一行\n第二行"})
        p_plain({"kind": "note", "text": "补充说明"})
        self.assertNotIn("\x1b[", plain.getvalue())
        self.assertEqual(plain.getvalue().splitlines(), [
            "12:00:00   r1 REVIEW codex_cli/gpt ... BLOCKED (1m05s)",
            "           第一行 第二行",
            "           补充说明",
        ])

        # 交互模式：子行淡色显示并按终端列宽截断
        tty = io.StringIO()
        p_tty = ui.Progress(stream=tty, clock=lambda: "12:00:00", interactive=True, columns=32)
        p_tty({"kind": "step_end", "step": "REVIEW", "round": 1, "runner": "codex_cli", "model": "gpt",
               "status": "REJECT", "duration_sec": 125.0, "summary": "这是一条超过终端宽度的审查摘要用于验证截断"})
        lines = tty.getvalue().splitlines()
        self.assertIn("(2m05s)", ui.ANSI_RE.sub("", lines[0]))
        self.assertIn(ui.DIM, lines[1])
        self.assertLess(ui.display_width(lines[1]), 32)
        self.assertTrue(ui.ANSI_RE.sub("", lines[1]).endswith("..."))


class UISpinnerLifecycleTests(unittest.TestCase):
    def test_cli_reexports_progress(self):
        self.assertIs(CLIProgress, ui.Progress)

    def test_spinner_ticks_with_monotonic_and_final_uses_event_duration(self):
        buf = io.StringIO()
        ticks = iter([100.0, 102.0, 165.0, 166.0, 167.0, 168.0])
        last = 168.0

        def fake_monotonic():
            nonlocal last
            try:
                last = next(ticks)
            except StopIteration:
                pass
            return last

        p = ui.Progress(stream=buf, clock=lambda: "12:00:00", interactive=True,
                        monotonic=fake_monotonic, interval=0.01, columns=80, env={"WT_SESSION": "1"})
        p({"kind": "step_start", "step": "IMPLEMENT", "round": 1, "runner": "codex_cli", "model": "gpt-5.4"})
        thread = p._thread
        self.assertIsNotNone(thread)
        self.assertTrue(thread.daemon)
        deadline = time.monotonic() + 1.0
        while "(1m05s)" not in buf.getvalue() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertIn("(1m05s)", buf.getvalue())

        # 终态行耗时必须采用事件中的 duration_sec，而非 spinner 计时器值
        p({"kind": "step_end", "step": "IMPLEMENT", "round": 1, "runner": "codex_cli", "model": "gpt-5.4",
           "status": "OK", "duration_sec": 4.2})
        self.assertFalse(thread.is_alive())
        self.assertIsNone(p._thread)
        final_line = ui.ANSI_RE.sub("", buf.getvalue().splitlines()[-1].split("\r")[-1])
        self.assertEqual(final_line, "12:00:00 ✓ r1 IMPLEMENT codex_cli/gpt-5.4 ... OK (4.2s)")

    def test_unpaired_events_pause_next_step_and_repeated_close(self):
        buf = io.StringIO()
        p = ui.Progress(stream=buf, clock=lambda: "12:00:00", interactive=True,
                        interval=0.01, columns=80, env={})

        # 1. 无 step_start 直接 step_end（人工续跑）不启线程
        p({"kind": "step_end", "step": "REVIEW", "round": 1, "runner": "gui_manual", "model": "",
           "status": "PASS", "duration_sec": 0})
        self.assertIsNone(p._thread)

        # 2. step_start 后直接 paused，停止线程且二次 paused 不重复打印
        p({"kind": "step_start", "step": "IMPLEMENT", "round": 1, "runner": "codex_cli", "model": "gpt-5.4"})
        t1 = p._thread
        p({"kind": "paused", "reason": "scope_violation"})
        self.assertFalse(t1.is_alive())
        snap = buf.getvalue()
        p({"kind": "paused", "reason": "scope_violation"})
        self.assertEqual(buf.getvalue(), snap)
        self.assertIn(f"{ui.YELLOW}PAUSED (scope_violation){ui.RESET}", snap)

        # 3. 新步骤开始前自动回收旧线程，不泄漏活跃线程
        p({"kind": "step_start", "step": "TEST", "round": 1, "suite": "unit"})
        t2 = p._thread
        p({"kind": "step_start", "step": "REVIEW", "round": 1, "runner": "agy_cli", "model": "neon"})
        t3 = p._thread
        self.assertFalse(t2.is_alive())
        self.assertIsNot(t2, t3)

        # 3b. task_start / final_start 同样先回收未闭合的旧线程并加粗标题
        p({"kind": "task_start", "index": 1, "total": 2, "task": "T1", "title": "演示"})
        self.assertFalse(t3.is_alive())
        self.assertIn(f"{ui.BOLD}[1/2] T1 演示{ui.RESET}", buf.getvalue())
        p({"kind": "step_start", "step": "FINAL", "round": None, "suite": "full"})
        t4 = p._thread
        p({"kind": "final_start"})
        self.assertFalse(t4.is_alive())
        self.assertIn(f"{ui.BOLD}FINAL{ui.RESET}", buf.getvalue())

        # 4. 异常或 Ctrl+C 时 close() 停止线程并闭合行，重复 close() 幂等
        p({"kind": "step_start", "step": "FINAL", "round": None, "suite": "full"})
        t5 = p._thread
        p.close()
        self.assertFalse(t5.is_alive())
        self.assertFalse(p.open)
        after_first_close = buf.getvalue()
        self.assertTrue(after_first_close.endswith(f"{ui.RESET}\n"))
        p.close()
        p.close()
        self.assertEqual(buf.getvalue(), after_first_close)

    def test_cli_main_closes_spinner_on_keyboard_interrupt(self):
        from src import cli

        buf = FakeTTY(tty=True, encoding="utf-8")
        started_thread = None

        class FakeEngine:
            def __init__(self, root, factory, on_progress=None, home=None):
                self.on_progress = on_progress

            def execute(self, *args, **kwargs):
                nonlocal started_thread
                self.on_progress({"kind": "step_start", "step": "IMPLEMENT", "round": 1,
                                  "runner": "codex_cli", "model": "gpt-5.4"})
                started_thread = self.on_progress._thread
                raise KeyboardInterrupt

        with (tempfile.TemporaryDirectory() as tmp,
              mock.patch.object(cli, "Engine", FakeEngine),
              mock.patch.object(ui, "_enable_windows_vt", return_value=True),
              mock.patch.dict("os.environ", {"NO_COLOR": "", "TERM": "xterm"}, clear=False),
              mock.patch("sys.stdout", buf)):
            with self.assertRaises(KeyboardInterrupt):
                cli.main(["run", RUN_ID], home=Path(tmp) / "home")

        self.assertIsNotNone(started_thread)
        self.assertFalse(started_thread.is_alive())
        self.assertTrue(buf.getvalue().endswith(f"{ui.RESET}\n"))

    def test_thread_start_failure_degrades_to_plain_text_without_aborting_or_masking(self):
        from src import cli

        buf = io.StringIO()
        p = ui.Progress(stream=buf, clock=lambda: "12:00:00", interactive=True, interval=0.01, columns=80)
        with mock.patch.object(ui.threading.Thread, "start", side_effect=RuntimeError("can't start new thread")):
            p({"kind": "step_start", "step": "IMPLEMENT", "round": 1, "runner": "codex_cli", "model": "gpt-5.4"})
            self.assertIsNone(p._thread)
            self.assertIsNone(p._stop)
            self.assertTrue(p.open)
            p({"kind": "step_end", "step": "IMPLEMENT", "round": 1, "runner": "codex_cli", "model": "gpt-5.4",
               "status": "OK", "duration_sec": 3.5})
            # 再次启动失败后直接 close()，不得触发 cannot join thread before it is started
            p({"kind": "step_start", "step": "TEST", "round": 1, "suite": "unit"})
            p.close()

        self.assertNotIn("\x1b[", buf.getvalue())
        self.assertEqual(buf.getvalue().splitlines(), [
            "12:00:00   r1 IMPLEMENT codex_cli/gpt-5.4 ... OK (3.5s)",
            "12:00:00   r1 TEST unit ... ",
        ])

        # 在 cli.main() 路径中，线程启动失败后若步骤自身抛出异常，finally 的 close() 不应掩盖原始异常
        tty = FakeTTY(tty=True, encoding="utf-8")

        class BoomEngine:
            def __init__(self, root, factory, on_progress=None, home=None):
                self.on_progress = on_progress

            def execute(self, *args, **kwargs):
                self.on_progress({"kind": "step_start", "step": "IMPLEMENT", "round": 1,
                                  "runner": "codex_cli", "model": "gpt-5.4"})
                raise RuntimeError("original failure")

        with (tempfile.TemporaryDirectory() as tmp,
              mock.patch.object(cli, "Engine", BoomEngine),
              mock.patch.object(ui, "_enable_windows_vt", return_value=True),
              mock.patch.object(ui.threading.Thread, "start", side_effect=RuntimeError("can't start new thread")),
              mock.patch.dict("os.environ", {"NO_COLOR": "", "TERM": "xterm"}, clear=False),
              mock.patch("sys.stdout", tty)):
            with self.assertRaisesRegex(RuntimeError, "original failure"):
                cli.main(["run", RUN_ID], home=Path(tmp) / "home")

        self.assertTrue(tty.getvalue().endswith(" ... \n"))
