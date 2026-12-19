import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from src.cli import Progress, commands, main, show
from src.config import ENGINE_ROOT
from src.engine import TRANSITIONS, run_test
from src.models import Reason
from src.runners import route, verdict


RUN_ID = "20260101-001"


class CLI(unittest.TestCase):
    def test_launcher_from_another_directory(self):
        with tempfile.TemporaryDirectory() as folder:
            cmd = [str(ENGINE_ROOT / "wb.cmd")] if os.name == "nt" else [sys.executable, str(ENGINE_ROOT / "wb")]
            result = subprocess.run([*cmd, "schema"], cwd=folder, capture_output=True, check=True)
            self.assertEqual(json.loads(result.stdout), json.loads(
                (ENGINE_ROOT / "schema/tasks.v1.schema.json").read_bytes()))

    def test_read_only_commands(self):
        with tempfile.TemporaryDirectory() as folder, contextlib.redirect_stdout(io.StringIO()):
            base = Path(folder)
            engine = base / "engine"
            home = base / "home"
            self.assertEqual(main(["stats"], root=engine, home=home), 0)
            self.assertEqual(main(["status"], root=engine, home=home), 0)
            self.assertFalse(home.exists())
            self.assertEqual(list(base.iterdir()), [])

    def test_transition_table_and_commands(self):
        events = {Reason.NONE, Reason.TEST_FAILED, Reason.REVIEW_REJECTED, Reason.OVERRIDE}
        self.assertEqual(set(Reason) - events, TRANSITIONS.keys())
        s = dict(run_id=RUN_ID, status="PAUSED", current_step="IMPLEMENT",
                 current_task_index=0, task_order=["T1"], tasks={"T1": {"tested_tree": "tree"}},
                 recovery=dict(abort=False, to_start=False), in_flight=None)
        for reason, allowed in TRANSITIONS.items():
            options = commands(dict(s, pause_reason=reason))
            self.assertEqual(f"wb run {RUN_ID}" in options, "resume" in allowed, reason)
            self.assertEqual(any(x.startswith("wb approve") for x in options), "approve" in allowed)
            for start in ("implement", "test", "review"):
                self.assertEqual(any("--from " + start in x for x in options), start in allowed)

        # 无有效测试凭证时，review_blocked 省略必然折返重测的 --from review，而 review_mutated 仍保留唯一入口
        no_cert = dict(s, tasks={"T1": {"tested_tree": None}})
        blocked_opts = commands(dict(no_cert, pause_reason=Reason.REVIEW_BLOCKED))
        self.assertNotIn(f"wb run {RUN_ID} --from review", blocked_opts)
        self.assertIn(f"wb run {RUN_ID} --from implement", blocked_opts)
        self.assertIn(f"wb run {RUN_ID} --from test", blocked_opts)
        mutated_opts = commands(dict(no_cert, pause_reason=Reason.REVIEW_MUTATED))
        self.assertIn(f"wb run {RUN_ID} --from review", mutated_opts)

    def test_show_formats_evidence_paths_hints_and_ascii_fallback(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            home = base / "home"
            git_dir = base / "workspace" / ".git"
            git_dir.mkdir(parents=True)
            lock = git_dir / "wb.lock"
            lock.write_text(json.dumps({
                "engine": str(home.resolve()), "run_id": RUN_ID,
                "workspace": str((base / "workspace").resolve()),
            }), encoding="utf-8")
            state = dict(
                run_id=RUN_ID, project="demo", workspace=str(base / "workspace"),
                git_common_dir=str(git_dir), status="PAUSED", current_step="TEST",
                pause_reason=Reason.REVIEW_BLOCKED,
                pause_detail="回归对照未通过，见 T2/02_control.log",
                project_config={"max_revisions": 2}, task_order=["T1", "T2"], current_task_index=1,
                in_flight=None, manual_pending=None,
                tasks={
                    "T1": {"title": "步骤一", "round": 1, "tested_tree": "a", "history": []},
                    "T2": {
                        "title": "步骤二", "round": 2, "extra_rounds": 0, "tested_tree": None,
                        "last_review": "T2/01_review.md",
                        "history": [{
                            "seq": 2, "step": "TEST", "round": 2, "result": "PAUSED",
                            "tests": [{
                                "argv": ["python", "-m", "unittest"],
                                "log": "T2/02_test_unit.log", "code": 0,
                                "before": "a" * 40, "after": "a" * 40,
                                "duration_sec": 1.5,
                                "control": {
                                    "base": "b" * 40, "tree": "c" * 40, "files": ["tests/test_app.py"],
                                    "candidate": "a" * 40, "code": 1,
                                    "duration_sec": 12.0, "log": "T2/02_control.log",
                                },
                            }],
                        }],
                    },
                },
                final={"history": []},
            )
            buf = io.StringIO()
            show(state, home=home, show_lock=False, stream=buf)
            out = buf.getvalue()
            self.assertIn("-- PAUSED / TEST --", out)
            self.assertIn("[2/2] T2 步骤二", out)
            self.assertIn("第 2/3 轮", out)
            self.assertNotIn("wb.lock", out)
            self.assertNotIn("'argv'", out)
            self.assertIn("INCONCLUSIVE", out)
            self.assertIn("基准:起点", out)
            self.assertIn(str((home / f"runs/{RUN_ID}/T2/02_test_unit.log").resolve()), out)
            self.assertIn(str((home / f"runs/{RUN_ID}/T2/02_control.log").resolve()), out)
            self.assertIn(str((home / f"runs/{RUN_ID}/T2/01_review.md").resolve()), out)

            # 带 previous_reject 基准字段时应展示具体驳回序号
            state["tasks"]["T2"]["history"][0]["tests"][0]["control"].update(
                base_kind="previous_reject", base_review_seq=1, outcome="OK",
            )
            prev_buf = io.StringIO()
            show(state, home=home, show_lock=False, stream=prev_buf)
            self.assertIn("基准:驳回#1", prev_buf.getvalue())
            self.assertIn("当前测试凭证已失效", out)
            self.assertNotIn("--from review", out)
            self.assertIn("回滚或中止", out)

            # 锁缺失时即使 show_lock=False 也必须告警
            lock.unlink()
            missing_buf = io.StringIO()
            show(state, home=home, show_lock=False, stream=missing_buf)
            self.assertIn("(缺失)", missing_buf.getvalue())

            # 真实 ASCII 编码流下不得抛出 UnicodeEncodeError 且降级分隔符
            raw_ascii = io.BytesIO()
            ascii_stream = io.TextIOWrapper(raw_ascii, encoding="ascii")
            show(state, home=home, show_lock=True, stream=ascii_stream)
            ascii_out = raw_ascii.getvalue().decode("ascii")
            self.assertIn("-- PAUSED / TEST --", ascii_out)
            self.assertIn(" | ", ascii_out)
            self.assertIn(RUN_ID, ascii_out)

            # 测试退出码为 0 但改写工作区（before != after）时，状态页优先显示 MUTATED
            mutated_state = dict(
                state,
                status="PAUSED", current_step="FINAL",
                pause_reason=Reason.FINAL_FAILED, pause_detail="full 退出 0，日志 final/01_test_full.log",
                final={"history": [{
                    "seq": 1, "step": "FINAL", "round": None, "result": "OK",
                    "tests": [{
                        "argv": ["python", "-m", "unittest"],
                        "log": "final/01_test_full.log", "code": 0,
                        "before": "a" * 40, "after": "b" * 40,
                        "duration_sec": 1.0,
                    }],
                }]},
            )
            mutated_buf = io.StringIO()
            show(mutated_state, home=home, show_lock=False, stream=mutated_buf)
            self.assertIn("MUTATED  exit=0", mutated_buf.getvalue())
            self.assertNotIn("OK  exit=0", mutated_buf.getvalue())

            # DONE 终态无多余尾空行
            done_state = dict(state, status="DONE", current_step="FINAL", pause_reason=Reason.NONE, pause_detail="")
            done_buf = io.StringIO()
            show(done_state, home=home, show_lock=False, stream=done_buf)
            self.assertFalse(done_buf.getvalue().endswith("\n\n"))

            # 终态运行遇到本运行未释放的锁才报残留；遇到新运行、其他数据目录或其他工作区的有效锁不得误报残留
            lock.write_text(json.dumps({
                "engine": str(home.resolve()), "run_id": RUN_ID,
                "workspace": str((base / "workspace").resolve()),
            }), encoding="utf-8")
            leftover_buf = io.StringIO()
            show(done_state, home=home, show_lock=False, stream=leftover_buf)
            self.assertIn("(残留)", leftover_buf.getvalue())

            lock.write_text(json.dumps({
                "engine": str(home.resolve()), "run_id": "20260101-002",
                "workspace": str((base / "workspace").resolve()),
            }), encoding="utf-8")
            other_run_quiet = io.StringIO()
            show(done_state, home=home, show_lock=False, stream=other_run_quiet)
            self.assertNotIn("wb.lock", other_run_quiet.getvalue())
            other_run_shown = io.StringIO()
            show(done_state, home=home, show_lock=True, stream=other_run_shown)
            self.assertIn("(已释放，当前由 20260101-002 占用)", other_run_shown.getvalue())
            self.assertNotIn("(残留)", other_run_shown.getvalue())

            active_stolen = io.StringIO()
            show(state, home=home, show_lock=False, stream=active_stolen)
            self.assertIn("(已被 20260101-002 占用)", active_stolen.getvalue())

            # 同一数据目录与运行编号但工作区不同时，活跃运行告警、终态不报残留
            other_ws = (base / "other_workspace").resolve()
            lock.write_text(json.dumps({
                "engine": str(home.resolve()), "run_id": RUN_ID,
                "workspace": str(other_ws),
            }), encoding="utf-8")
            active_wrong_ws = io.StringIO()
            show(state, home=home, show_lock=False, stream=active_wrong_ws)
            self.assertIn(f"(已被 其他工作区 {other_ws} 占用)", active_wrong_ws.getvalue())
            done_wrong_ws = io.StringIO()
            show(done_state, home=home, show_lock=True, stream=done_wrong_ws)
            self.assertIn(f"(已释放，当前由 其他工作区 {other_ws} 占用)", done_wrong_ws.getvalue())
            self.assertNotIn("(残留)", done_wrong_ws.getvalue())

            other_home = (base / "other_home").resolve()
            lock.write_text(json.dumps({
                "engine": str(other_home), "run_id": RUN_ID,
                "workspace": str((base / "workspace").resolve()),
            }), encoding="utf-8")
            other_home_buf = io.StringIO()
            show(done_state, home=home, show_lock=True, stream=other_home_buf)
            self.assertIn(f"(已释放，当前由 {other_home} {RUN_ID} 占用)", other_home_buf.getvalue())
            self.assertNotIn("(残留)", other_home_buf.getvalue())

            lock.write_text("not-json", encoding="utf-8")
            corrupt_buf = io.StringIO()
            show(done_state, home=home, show_lock=False, stream=corrupt_buf)
            self.assertIn("(异常)", corrupt_buf.getvalue())

    def test_parser_requires_terminating_pair(self):
        ok = "VERDICT: PASS\nSUMMARY: ok"
        for text in ["", "PASS", ok + "\nmore", ok + "\nVERDICT: REJECT", "VERDICT: PASS\nSUMMARY:   "]:
            self.assertEqual(verdict(text), (None, None))
        self.assertEqual(verdict(ok + "\n\x1b[31mVERDICT: REJECT\x1b[0m\r\nSUMMARY: 错误\n"),
                         ("REJECT", "错误"))

    def test_role_defaults_and_invalid_selection(self):
        from src.config import load_config
        with tempfile.TemporaryDirectory() as folder:
            config = load_config(home=Path(folder) / "home")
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
