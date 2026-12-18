import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from src.cli import Progress, commands, main
from src.config import ENGINE_ROOT
from src.engine import TRANSITIONS, run_test
from src.models import Reason
from src.runners import route, verdict


class CLI(unittest.TestCase):
    def test_launcher_from_another_directory(self):
        with tempfile.TemporaryDirectory() as folder:
            cmd = [str(ENGINE_ROOT / "wb.cmd")] if os.name == "nt" else [sys.executable, str(ENGINE_ROOT / "wb")]
            result = subprocess.run([*cmd, "schema"], cwd=folder, capture_output=True, check=True)
            self.assertEqual(json.loads(result.stdout), json.loads(
                (ENGINE_ROOT / "schema/tasks.v1.schema.json").read_bytes()))

    def test_read_only_commands(self):
        with tempfile.TemporaryDirectory() as folder, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["stats"], root=Path(folder)), 0)
            self.assertEqual(main(["status"], root=Path(folder)), 0)
            self.assertEqual(list(Path(folder).iterdir()), [])

    def test_transition_table_and_commands(self):
        events = {Reason.NONE, Reason.TEST_FAILED, Reason.REVIEW_REJECTED, Reason.OVERRIDE}
        self.assertEqual(set(Reason) - events, TRANSITIONS.keys())
        s = dict(run_id="20261216-001", status="PAUSED", current_step="IMPLEMENT",
                 current_task_index=0, task_order=["T1"], tasks={"T1": {"tested_tree": "tree"}},
                 recovery=dict(abort=False, to_start=False), in_flight=None)
        for reason, allowed in TRANSITIONS.items():
            options = commands(dict(s, pause_reason=reason))
            self.assertEqual("wb run 20261216-001" in options, "resume" in allowed, reason)
            self.assertEqual(any(x.startswith("wb approve") for x in options), "approve" in allowed)
            for start in ("implement", "test", "review"):
                self.assertEqual(any("--from " + start in x for x in options), start in allowed)

    def test_parser_requires_terminating_pair(self):
        ok = "VERDICT: PASS\nSUMMARY: ok"
        for text in ["", "PASS", ok + "\nmore", ok + "\nVERDICT: REJECT", "VERDICT: PASS\nSUMMARY:   "]:
            self.assertEqual(verdict(text), (None, None))
        self.assertEqual(verdict(ok + "\n\x1b[31mVERDICT: REJECT\x1b[0m\r\nSUMMARY: 错误\n"),
                         ("REJECT", "错误"))

    def test_role_defaults_and_invalid_selection(self):
        from src.config import load_config
        config = load_config()
        old = {"review": {"runner": "gui_manual", "model": "old"}}
        self.assertEqual(route(config, old, "review", model="")["model"], "")
        config["runners"]["codex_cli"]["default_model"] = "new"
        self.assertEqual(route(config, old, "review", runner="codex_cli")["model"], "new")
        self.assertEqual(route(config, old, "review", runner="agy_cli"),
                         {"runner": "agy_cli", "model": config["runners"]["agy_cli"]["default_model"]})
        with self.assertRaises(ValueError):
            route(config, old, "review", runner="claude_cli")
        with self.assertRaises(ValueError):
            route(config, old, "review", model="bad & value")

    def test_real_test_timeout(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            code, duration = run_test([sys.executable, "-c", "import time; time.sleep(10)"],
                                      path, 0.5, path / "timeout.log")
            self.assertEqual(code, "timeout")
            self.assertLess(duration, 9)

    def test_progress_formatter_single_line_and_pause(self):
        buf = io.StringIO()
        p = Progress(stream=buf, clock=lambda: "12:00:00")
        p({"kind": "task_start", "index": 1, "total": 2, "task": "T1", "title": "修复"})
        p({"kind": "step_start", "step": "IMPLEMENT", "round": 1, "runner": "codex_cli", "model": "gpt-5.4"})
        p({"kind": "step_end", "step": "IMPLEMENT", "round": 1, "runner": "codex_cli", "model": "gpt-5.4",
           "status": "OK", "duration_sec": 12.4})
        p({"kind": "step_start", "step": "TEST", "round": 1, "suite": "unit"})
        p({"kind": "step_end", "step": "TEST", "round": 1, "suite": "unit", "status": "OK", "duration_sec": 4.23})
        p({"kind": "step_start", "step": "REVIEW", "round": 1, "runner": "agy_cli", "model": "gemini-3.1-pro"})
        p({"kind": "step_end", "step": "REVIEW", "round": 1, "runner": "agy_cli", "model": "gemini-3.1-pro",
           "status": "PASS", "duration_sec": 35.1})
        p({"kind": "final_start"})
        p({"kind": "step_start", "step": "FINAL", "round": None, "suite": "full"})
        p({"kind": "step_end", "step": "FINAL", "round": None, "suite": "full", "status": "OK", "duration_sec": 0.5})
        p({"kind": "step_start", "step": "IMPLEMENT", "round": 1, "runner": "gui_manual", "model": ""})
        p({"kind": "step_end", "step": "IMPLEMENT", "round": 1, "runner": "gui_manual", "model": "",
           "status": "WAITING_MANUAL", "duration_sec": 0})
        # 人工交接续跑时没有 step_start，直接收到 step_end
        p({"kind": "step_end", "step": "REVIEW", "round": 1, "runner": "gui_manual", "model": "",
           "status": "PASS", "duration_sec": 0})
        # 未闭合的行遇到 paused 时收尾，已闭合后再收到 paused 不重复打印
        p({"kind": "step_start", "step": "IMPLEMENT", "round": 1, "runner": "codex_cli", "model": "gpt-5.4"})
        p({"kind": "paused", "reason": "scope_violation"})
        p({"kind": "paused", "reason": "scope_violation"})
        self.assertEqual(buf.getvalue().splitlines(), [
            "12:00:00 [1/2] T1 修复",
            "12:00:00   r1 IMPLEMENT codex_cli/gpt-5.4 ... OK (12s)",
            "12:00:00   r1 TEST unit ... OK (4.2s)",
            "12:00:00   r1 REVIEW agy_cli/gemini-3.1-pro ... PASS (35s)",
            "12:00:00 FINAL",
            "12:00:00   TEST full ... OK (0.5s)",
            "12:00:00   r1 IMPLEMENT gui_manual ... WAITING_MANUAL",
            "12:00:00   r1 REVIEW gui_manual ... PASS (0.0s)",
            "12:00:00   r1 IMPLEMENT codex_cli/gpt-5.4 ... PAUSED (scope_violation)",
        ])
