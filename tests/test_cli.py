import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from src.cli import commands, main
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
