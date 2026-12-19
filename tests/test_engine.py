import json
import shutil
import sys
from pathlib import Path
from unittest.mock import patch

from src.config import ENGINE_ROOT
from src.engine import Engine
from src.lock import Busy, file_lock
from src.report import statistics
from src.runners import RunResult

if __package__:
    from .test_git_ops import GitFixture
else:
    from test_git_ops import GitFixture

PASS = "VERDICT: PASS\nSUMMARY: 已独立核对"
REQUEST_CONTROL = "EVIDENCE: REGRESSION\nVERDICT: BLOCKED\nSUMMARY: 需要对照"
REJECT = "具体问题\nVERDICT: REJECT\nSUMMARY: 需要改动"


class FakeRunner:
    def __init__(self):
        self.actions = []
        self.calls = []

    def factory(self, name, config):
        self.name = name
        return self

    def run(self, prompt, workdir, output_file, model, timeout_sec, step):
        self.calls.append((step, self.name, model, prompt))
        action = self.actions.pop(0)
        if callable(action):
            action = action()
        if action == "WAIT":
            return RunResult("WAITING_MANUAL", None, output_file, 0)
        if isinstance(action, tuple):
            code, text = action
        else:
            code, text = 0, action
        output_file.write_text(text, encoding="utf-8")
        return RunResult("FAILED" if code else "OK", code, output_file, 0.1)


class Flow(GitFixture):
    def setUp(self):
        super().setUp()
        self.engine = self.base / "engine"
        self.home = self.base / "home"
        (self.engine / "prompts").mkdir(parents=True)
        (self.home / "projects").mkdir(parents=True)
        for role in ("implement", "review"):
            (self.engine / f"prompts/{role}.md").write_text("HEADER " + role, encoding="utf-8")
        shutil.copyfile(ENGINE_ROOT / "config.toml", self.engine / "config.toml")
        self.config = self.home / "projects/demo.toml"
        self.configure()
        self.draft = self.base / "input.json"
        self.task = dict(id="T1", title="示例任务", goal="实现功能", allowed_files=["a.txt"],
                         acceptance=["新值正确"])
        self.fake = FakeRunner()
        self.calls = self.fake.calls

    def configure(self, test="print('OK')", final="print('FULL')", budget=2, limit=200000):
        def argv(code):
            return json.dumps([sys.executable, "-c", code], ensure_ascii=False)

        self.config.write_text(f"""
name = "demo"
workspace = "{self.root.as_posix()}"
max_revisions = {budget}
test_timeout_sec = 10
untracked_max_mb = 1
diff_max_bytes = {limit}
generated_files = ["auto.lock"]
default_suite = "unit"
final_suites = ["full"]
[test_suites]
unit = {argv(test)}
full = {argv(final)}
""", encoding="utf-8")

    def init(self, *tasks):
        self.draft.write_text(json.dumps(dict(schema_version="1", project="demo", title="DEMO",
                              tasks=tasks or [self.task], global_constraints=["避免改接口"])), encoding="utf-8")
        s = Engine(self.engine, self.fake.factory, home=self.home).init(self.draft)
        self.rid = s["run_id"]
        self.folder = self.home / "runs" / self.rid
        self.state_path = self.folder / "state.json"
        self.history = self.home / "data/history.jsonl"
        self.lock = self.root / ".git/wb.lock"
        return s

    def execute(self, action="run", **kwargs):
        return Engine(self.engine, self.fake.factory, home=self.home).execute(self.rid, action, **kwargs)

    def change(self, value, name="a.txt", reply="实施者的私有日志"):
        def edit():
            self.put(name, value)
            return reply
        return edit

    def test_two_tasks_final_and_history(self):
        s = self.init(self.task, dict(self.task, id="T2"))
        self.fake.actions = [self.change("v1"), PASS, self.change("v2"), PASS]
        result = self.execute()
        self.assertEqual(result["status"], "DONE")
        a, b = result["tasks"].values()
        self.assertEqual(a["tree_pre"], s["tree_run_start"])
        self.assertEqual(b["tree_pre"], a["done_tree"])
        self.assertEqual(b["done_tree"], result["final"]["tree"])
        self.assertIn("已独立核对", self.calls[2][-1])
        self.assertNotIn("实施者的私有日志", self.calls[1][-1])
        self.assertFalse(self.lock.exists())
        self.assertTrue((self.folder / "summary.md").exists())
        self.assertEqual(self.execute()["status"], "DONE")
        self.assertEqual(len(self.history.read_text(encoding="utf-8").splitlines()), 1)
        self.assertEqual(self.git("rev-parse", "HEAD").decode(), s["base_head"])
        self.assertEqual(self.git("diff", "--cached"), b"")
        self.assertTrue(statistics(self.home, "demo"))
        self.assertFalse(statistics(self.home, "unrelated"))

    def test_budget_retest_and_review(self):
        self.configure(test="assert open('a.txt').read() != 'bad', 'BADTEST'", budget=1)
        self.init()
        self.fake.actions = [self.change("bad"), self.change("ok"), REJECT]
        s = self.execute()
        self.assertEqual(s["pause_reason"], "max_revisions")
        self.assertIn("BADTEST", self.calls[1][-1])
        with self.assertRaises(ValueError):
            self.execute(from_step="review")
        self.fake.actions = [self.change("fixed"), PASS]
        s = self.execute(from_step="implement")
        self.assertEqual(s["status"], "DONE")
        self.assertEqual(s["tasks"]["T1"]["round"], 3)
        self.assertIn("具体问题", self.calls[-1][-1])
        self.assertTrue(all("HEADER" in x[-1] and "避免改接口" in x[-1] for x in self.calls))

    def test_retry_and_manual_recovery(self):
        self.init()
        self.fake.actions = [(1, "429"), "WAIT"]
        self.assertEqual(self.execute(runner="codex_cli", model="alpha")["pause_reason"], "quota")
        s = self.execute(runner="gui_manual")
        self.assertEqual(s["status"], "WAITING_MANUAL")
        self.assertEqual(self.calls[-1][2], "")
        self.assertIn("429", self.calls[-1][-1])
        self.assertTrue((self.folder / "T1/01_impl.log").exists())
        with self.assertRaises(Busy):
            Engine(self.engine, home=self.home).init(self.draft)
        self.put("a.txt", "manual")
        self.fake.actions = ["WAIT"]
        s = self.execute()
        self.assertEqual(s["status"], "WAITING_MANUAL")
        self.assertEqual(self.execute()["status"], "WAITING_MANUAL")
        (self.folder / s["manual_pending"]["output"]).write_text(PASS, encoding="utf-8")
        self.assertEqual(self.execute()["status"], "DONE")

    def test_scope_override_review_mutation_and_retest(self):
        self.init()
        self.fake.actions = [self.change("extra", "other.txt")]
        self.assertEqual(self.execute()["pause_reason"], "scope_violation")
        with self.assertRaises(ValueError):
            self.execute(from_step="test")
        self.fake.actions = [self.change("new", reply=PASS)]
        s = self.execute(allow_scope_override=True, reason="批准额外路径")
        self.assertEqual(s["pause_reason"], "review_mutated_workspace")
        self.assertEqual((self.root / "a.txt").read_text(), "new")
        self.fake.actions = [PASS]
        s = self.execute(from_step="review")
        self.assertEqual(s["status"], "DONE")
        self.assertEqual(sum(e["step"] == "TEST" for e in s["tasks"]["T1"]["history"]), 2)

    def test_rollback_restarts_without_reusing_numbers(self):
        self.init()
        self.fake.actions = [self.change("oops", "other.txt")]
        self.execute()
        self.assertEqual(self.execute("rollback")["pause_reason"], "rolled_back")
        self.assertFalse((self.root / "other.txt").exists())
        self.fake.actions = ["nothing"]
        self.assertEqual(self.execute()["pause_reason"], "no_changes")
        self.assertTrue((self.folder / "T1/01_impl.log").exists())
        self.assertTrue((self.folder / "T1/02_impl.log").exists())
        with self.assertRaises(ValueError):
            self.execute("approve", reason=" ")
        s = self.execute("approve", reason="接受空任务")
        self.assertEqual(s["tasks"]["T1"]["status"], "DONE")
        self.assertEqual(self.execute()["status"], "DONE")

    def test_interruption_lock_and_abort(self):
        self.init()
        with file_lock(self.folder / "run.lock"), self.assertRaises(Busy):
            self.execute()
        self.fake.actions = [lambda: sys.exit(7)]
        with self.assertRaises(SystemExit):
            self.execute()
        self.assertEqual(self.execute()["pause_reason"], "interrupted_external")
        self.assertEqual(len(self.calls), 1)
        self.fake.actions = ["WAIT"]
        self.assertEqual(self.execute(reason="进程已停止")["status"], "WAITING_MANUAL")
        self.assertEqual(self.execute("abort")["status"], "ABORTED")
        self.assertFalse(self.lock.exists())

    def test_final_repair_is_reviewed(self):
        self.configure(final="assert open('a.txt').read() == 'repaired', 'FULLFAIL'")
        self.init()
        original = (self.folder / "tasks.json").read_bytes()
        self.fake.actions = [self.change("v1"), PASS]
        self.assertEqual(self.execute()["pause_reason"], "final_regression_failed")
        self.assertEqual(self.execute()["pause_reason"], "final_regression_failed")
        self.put("a.txt", "repaired")
        self.fake.actions = [PASS]
        s = self.execute()
        self.assertEqual(s["status"], "DONE")
        self.assertEqual(s["task_order"], ["T1", "R1"])
        self.assertEqual(s["tasks"]["R1"]["tree_pre"], s["tasks"]["T1"]["done_tree"])
        self.assertEqual(s["tasks"]["R1"]["done_tree"], s["final"]["tree"])
        self.assertEqual(self.calls[-1][0], "REVIEW")
        self.assertEqual((self.folder / "tasks.json").read_bytes(), original)

    def test_stable_retry_and_latest_failed_test_revokes_approval(self):
        self.configure(test="import pathlib; p=pathlib.Path('auto.lock'); "
                            "p.write_text('generated'); assert not pathlib.Path('fail.local').exists()",
                       budget=0)
        self.init()
        self.fake.actions = [self.change("v1"), "VERDICT: BLOCKED\nSUMMARY: 需要确认"]
        s = self.execute()
        self.assertEqual(s["pause_reason"], "review_blocked")
        self.assertEqual(len([e for e in s["tasks"]["T1"]["history"] if e["step"] == "TEST"]), 2)
        self.put("fail.local", "yes")
        s = self.execute(from_step="test")
        self.assertEqual(s["pause_reason"], "max_revisions")
        self.assertIsNone(s["tasks"]["T1"]["tested_tree"])
        with self.assertRaises(ValueError):
            self.execute("approve", reason="旧凭证无效")

    def test_unstable_test_and_out_of_scope(self):
        self.configure(test="open('auto.lock','a').write('x')")
        self.init()
        self.fake.actions = [self.change("v1")]
        self.assertEqual(self.execute()["pause_reason"], "test_mutated_workspace")
        self.assertEqual(self.execute("abort", rollback=True)["status"], "ABORTED")
        self.configure(test="open('bad.txt','a').write('x')")
        self.init()
        self.fake.actions = [self.change("v2")]
        self.assertEqual(self.execute()["pause_reason"], "scope_violation")

    def test_failure_git_check_before_result(self):
        self.init()
        def staged():
            self.put("a.txt", "changed")
            self.git("add", "a.txt")
            return 1, "fail"
        self.fake.actions = [staged]
        self.assertEqual(self.execute()["pause_reason"], "index_changed")
        with self.assertRaises(ValueError):
            self.execute("approve", reason="不允许")
        self.assertEqual(self.execute("abort")["status"], "ABORTED")
        self.assertEqual(self.git("show", ":a.txt"), b"changed")

    def test_repair_explicit_then_do_not_auto_loop(self):
        self.configure(final="assert open('a.txt').read() == 'yes', 'FULLFAIL'")
        self.init()
        self.fake.actions = [self.change("v1"), PASS]
        self.assertEqual(self.execute()["pause_reason"], "final_regression_failed")
        self.fake.actions = [self.change("yes"), PASS]
        s = self.execute(from_step="implement")
        self.assertEqual(s["status"], "DONE")
        self.assertIn("FULLFAIL", self.calls[2][-1])
        self.assertEqual(s["final"]["seq"], 2)

    def test_final_generated_change_is_not_human_repair(self):
        self.configure(final="open('auto.lock','w').write('generated')")
        self.init()
        self.fake.actions = [self.change("v1"), PASS]
        self.assertEqual(self.execute()["pause_reason"], "final_regression_failed")
        s = self.execute()
        self.assertEqual(s["task_order"], ["T1"])
        self.assertEqual(s["status"], "PAUSED")
        self.assertEqual(self.execute("rollback")["pause_reason"], "rolled_back")
        self.assertFalse((self.root / "auto.lock").exists())

    def test_approve_only_tested_and_review_rechecks(self):
        self.init()
        self.fake.actions = [self.change("v1"), "VERDICT: PASS\nSUMMARY: 好\nVERDICT: REJECT"]
        s = self.execute()
        self.assertEqual(s["pause_reason"], "verdict_parse_failed")
        self.put("a.txt", "v2")
        with self.assertRaises(ValueError):
            self.execute("approve", reason="换过版本")
        self.fake.actions = ["VERDICT: BLOCKED\nSUMMARY: 需要审批"]
        s = self.execute(from_step="review")
        self.assertEqual(s["pause_reason"], "review_blocked")
        self.assertTrue((self.folder / "T1/04_test_unit.log").exists())
        self.assertTrue((self.folder / "T1/03_review.md").exists())
        self.assertEqual(self.execute("approve", reason="已核验")["current_step"], "FINAL")
        self.assertEqual(self.execute()["status"], "DONE")

    def test_diff_limit_then_adjust_and_restart(self):
        self.configure(limit=1)
        self.init()
        self.fake.actions = [self.change("new"), PASS]
        self.assertEqual(self.execute()["pause_reason"], "diff_too_large")
        self.configure()
        self.assertEqual(self.execute()["status"], "DONE")

    def test_recover_after_history_written(self):
        from src import report
        self.init()
        original = report.append_once
        def crash(root, row):
            original(root, row)
            raise OSError("interrupted")
        with patch.object(report, "append_once", crash), self.assertRaises(OSError):
            self.execute("abort")
        self.assertTrue(self.lock.exists())
        self.assertEqual(self.execute()["status"], "ABORTED")
        self.assertEqual(len(self.history.read_text(encoding="utf-8").splitlines()), 1)
        self.assertFalse(self.lock.exists())

    def test_rollback_failure_holds_lock(self):
        self.init()
        self.fake.actions = ["WAIT"]
        self.execute()
        (self.root / "a.txt").unlink()
        self.put("a.txt/x.local", "protected")
        s = self.execute("abort", rollback=True)
        self.assertEqual(s["pause_reason"], "rollback_incomplete")
        self.assertTrue(self.lock.exists())
        self.assertEqual(self.execute()["status"], "PAUSED")
        self.assertEqual(self.execute("abort")["status"], "ABORTED")

    def test_drift_between_tasks_is_attributed_to_next(self):
        self.init(self.task, dict(self.task, id="T2"))
        self.fake.actions = ["nothing"]
        self.execute()
        self.execute("approve", reason="跳过")
        self.put("foreign.txt", "new")
        s = self.execute()
        self.assertEqual(s["current_task_index"], 1)
        self.assertEqual(s["pause_reason"], "scope_violation")
        self.assertEqual(s["tasks"]["T2"]["tree_pre"], s["tasks"]["T1"]["done_tree"])

    def test_termination_failure_blocks_automatic_restart(self):
        self.init()
        self.fake.actions = [self.change("v1")]
        import subprocess
        error = subprocess.CalledProcessError(1, ["taskkill"])
        with patch("src.engine.run_test", side_effect=error):
            s = self.execute()
        self.assertEqual(s["pause_reason"], "interrupted_external")
        self.assertEqual(self.execute()["pause_reason"], "interrupted_external")
        self.fake.actions = [PASS]
        self.assertEqual(self.execute(reason="进程停止")["status"], "DONE")

    def test_drift_while_finishing_before_history(self):
        self.init()
        self.fake.actions = [self.change("v1"), PASS]
        with patch("src.report.append_once", side_effect=OSError("disk full")), self.assertRaises(OSError):
            self.execute()
        self.put("a.txt", "not reviewed")
        self.assertEqual(self.execute()["pause_reason"], "final_regression_failed")
        self.assertTrue(self.lock.exists())

    def test_manual_replacement_keeps_diff_and_backup_identity(self):
        self.init()
        self.fake.actions = ["WAIT"]
        self.execute()
        self.put("a.txt", "half")
        self.fake.actions = [self.change("complete"), "WAIT"]
        pending = self.execute(runner="codex_cli")
        self.assertEqual(pending["status"], "WAITING_MANUAL")
        self.assertEqual(pending["tasks"]["T1"]["seq"], 4)
        artifacts = {p: p.read_bytes() for p in (self.folder / "T1").iterdir()}
        self.assertIn("half", self.calls[1][-1])
        s = self.execute("rollback", to_start=True)
        self.assertEqual(s["backup_seq"], 1)
        self.assertEqual(s["tasks"]["T1"]["status"], "PENDING")
        self.assertEqual(s["tasks"]["T1"]["seq"], pending["tasks"]["T1"]["seq"])
        self.assertEqual({p: p.read_bytes() for p in artifacts}, artifacts)
        self.assertIsNone(s["manual_pending"])

    def test_regression_repeat_rollback_keeps_completed_task(self):
        self.init(self.task, dict(self.task, id="T2"))
        self.fake.actions = [self.change("v1"), PASS, "WAIT"]
        self.execute()
        self.put("a.txt", "partial")
        for _ in range(2):
            s = self.execute("rollback")
            self.assertEqual(s["pause_reason"], "rolled_back")
            self.assertEqual(s["current_task_index"], 1)
            self.assertEqual(s["tasks"]["T1"]["status"], "DONE")
            self.assertEqual((self.root / "a.txt").read_text(), "v1")

    def test_regression_rollback_from_review_restarts_implementation(self):
        self.init()
        self.fake.actions = [self.change("v1"), "WAIT"]
        self.assertEqual(self.execute()["current_step"], "REVIEW")
        self.execute("rollback")
        self.fake.actions = [self.change("v2"), PASS]
        s = self.execute()
        self.assertEqual(self.calls[2][0], "IMPLEMENT")
        self.assertEqual(s["status"], "DONE")
        self.assertEqual((self.root / "a.txt").read_text(), "v2")

    def test_regression_manual_resume_after_index_gate(self):
        self.init()
        self.fake.actions = ["WAIT", PASS]
        self.execute()
        self.put("a.txt", "manual")
        self.git("add", "a.txt")
        self.assertEqual(self.execute("rollback")["pause_reason"], "index_changed")
        self.git("restore", "--staged", "a.txt")
        s = self.execute()
        self.assertEqual(s["status"], "DONE")
        events = s["tasks"]["T1"]["history"]
        self.assertEqual([(e["step"], e["result"]) for e in events[:2]],
                         [("IMPLEMENT", "OK"), ("GATE", "PAUSED")])

    def test_regression_to_start_excludes_retired_repair(self):
        # 仅让修复任务的测试通过，随后 FINAL 再次失败，留出回滚机会。
        self.configure(final=f"from pathlib import Path; p=Path({str(self.base / 'count')!r}); "
                             "n=int(p.read_text()) if p.exists() else 0; "
                             "p.write_text(str(n+1)); assert n == 1")
        self.init()
        self.fake.actions = [self.change("v1"), PASS, self.change("v2"), PASS]
        self.assertEqual(self.execute()["pause_reason"], "final_regression_failed")
        s = self.execute(from_step="implement")
        self.assertEqual(s["tasks"]["R1"]["status"], "DONE")
        self.execute("rollback", to_start=True)
        self.fake.actions = ["WAIT"]
        self.execute()
        self.assertNotIn("R1 修复最终回归", self.calls[-1][-1])
        self.execute("abort")
        self.assertNotIn("## R1 ", (self.folder / "summary.md").read_text(encoding="utf-8"))

    def test_unconfigured_live_run_stays_ready(self):
        self.init()
        with self.assertRaisesRegex(ValueError, "Runner"):
            Engine(self.engine, home=self.home).execute(self.rid)
        self.assertEqual(json.loads(self.state_path.read_bytes())["status"], "READY")

    def test_cli_exit_codes_and_no_duplicate_on_completion(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from src.cli import main
        self.init()
        self.fake.actions = ["WAIT"]
        def invoke(*args):
            with redirect_stdout(StringIO()):
                return main(list(args), root=self.engine, home=self.home, factory=self.fake.factory)

        self.assertEqual(invoke("run", self.rid), 3)
        self.assertEqual(invoke("status", self.rid), 0)
        self.assertEqual(invoke("run", self.rid), 2)
        self.assertEqual(invoke("abort", self.rid), 0)
        self.assertEqual(invoke("run", self.rid), 0)
        self.assertEqual(len(self.history.read_text(encoding="utf-8").splitlines()), 1)

    def prepare_regression(self, required=True):
        self.configure(test="import runpy; runpy.run_path('tests/test_app.py')")
        task = dict(self.task, allowed_files=["a.txt", "tests/test_app.py"])
        if required:
            task["regression_tests"] = ["tests/test_app.py"]
        self.init(task)

    def write_fix(self):
        self.put("tests/test_app.py", "from pathlib import Path\n"
                 "assert Path('a.txt').read_text() == 'fixed', 'expected fixed'\n")
        self.put("a.txt", "fixed")
        return "私有实施日志"

    def test_wb3_profile_and_proactive_evidence(self):
        from src.cli import main
        self.prepare_regression()
        self.fake.actions = [self.write_fix, PASS]
        self.assertEqual(main(["run", self.rid, "--profile", "neon"],
                              root=self.engine, home=self.home, factory=self.fake.factory), 0)
        self.assertEqual([c[1:3] for c in self.calls],
                         [("agy_cli", "gemini-4-neon-medium"), ("codex_cli", "gpt-6.3-astra")])
        prompt = self.calls[-1][-1]
        self.assertIn("AssertionError: expected fixed", prompt)
        self.assertIn("退出码 0", prompt)
        self.assertNotIn("私有实施日志", prompt)
        state = json.loads(self.state_path.read_bytes())
        self.assertIn(state["tree_run_start"], prompt)
        self.assertIn(state["final"]["tree"], prompt)
        self.assertEqual(state["role_overrides"]["review"]["model"], "gpt-6.3-astra")
        self.assertIn("回归对照", (self.folder / "summary.md").read_text(encoding="utf8"))
        self.assertEqual((self.root / "a.txt").read_text(), "fixed")

    def test_wb3_evidence_retry_once(self):
        self.prepare_regression(required=False)
        blocked = "EVIDENCE: REGRESSION\nVERDICT: BLOCKED\nSUMMARY: 缺少失败记录"
        self.fake.actions = [self.write_fix, blocked, blocked]
        s = self.execute(profile="codex")
        self.assertEqual(s["pause_reason"], "review_blocked")
        self.assertEqual([c[0] for c in self.calls], ["IMPLEMENT", "REVIEW", "REVIEW"])
        self.assertNotIn("AssertionError: expected fixed", self.calls[1][-1])
        self.assertIn("AssertionError: expected fixed", self.calls[2][-1])
        self.assertIn("缺少失败记录", self.calls[2][-1])
        self.assertEqual(s["tasks"]["T1"]["round"], 1)
        self.assertEqual(self.execute()["status"], "PAUSED")
        self.assertTrue(self.lock.exists())

    def test_evidence_retry_can_finish_without_handoff(self):
        self.prepare_regression(required=False)
        self.fake.actions = [self.write_fix, REQUEST_CONTROL, PASS]
        s = self.execute(profile="codex")
        self.assertEqual(s["status"], "DONE")
        events = s["tasks"]["T1"]["history"]
        tests = [e for e in events if e["step"] == "TEST"]
        self.assertEqual([e["result"] for e in tests], ["OK", "OK"])
        control = tests[-1]["tests"][0]["control"]
        self.assertEqual(control["candidate"], s["final"]["tree"])
        self.assertEqual(control["code"], 1)
        self.assertFalse(self.lock.exists())

    def test_wb3_inconclusive_baseline_cannot_pass(self):
        self.prepare_regression()
        def broken():
            self.put("tests/test_app.py", "from pathlib import Path\n"
                     "if Path('a.txt').read_text() != 'fixed': raise ImportError('broken')\n")
            self.put("a.txt", "fixed")
            return "log"
        self.fake.actions = [broken, PASS]
        s = self.execute()
        self.assertEqual(s["pause_reason"], "review_blocked")
        self.assertIsNone(s["tasks"]["T1"]["tested_tree"])
        self.assertEqual(len(self.calls), 1)

    def test_wb3_profile_bound_to_new_run(self):
        self.init()
        with self.assertRaises(ValueError):
            self.execute(profile="bad")
        self.fake.actions = ["WAIT"]
        s = self.execute(profile="neon")
        self.assertEqual(s["role_overrides"]["implement"]["runner"], "agy_cli")
        with self.assertRaises(ValueError):
            self.execute(profile="codex")
        self.execute("abort")
        self.assertEqual(self.init()["role_overrides"], {})

    def test_agy_review_uses_isolated_copy_and_blocks_copy_mutation(self):
        self.put("secret.local", "ignored-secret")
        (self.home / "config.local.toml").write_text(
            '[profiles.agy_review]\n'
            'implement = {runner = "codex_cli", model = "gpt-6.3-astra"}\n'
            'review = {runner = "agy_cli", model = "gemini-4-neon-medium"}\n',
            encoding="utf-8",
        )
        self.init()
        seen = []
        mutate_first = [True]

        class CopyCheckRunner:
            def factory(self_inner, name, config):
                self_inner.name = name
                return self_inner

            def run(self_inner, prompt, workdir, output_file, model, timeout_sec, step):
                if step == "IMPLEMENT":
                    self.put("a.txt", "fixed")
                    output_file.write_text("done", encoding="utf-8")
                    return RunResult("OK", 0, output_file, 0.1)
                seen.append({
                    "workdir": workdir,
                    "is_real": workdir.resolve() == self.root.resolve(),
                    "has_git": (workdir / ".git").exists(),
                    "has_ignored": (workdir / "secret.local").exists(),
                    "content": (workdir / "a.txt").read_text(encoding="utf-8"),
                })
                if mutate_first[0]:
                    mutate_first[0] = False
                    (workdir / "a.txt").write_text("tampered", encoding="utf-8")
                output_file.write_text(PASS, encoding="utf-8")
                return RunResult("OK", 0, output_file, 0.1)

        runner = CopyCheckRunner()
        s = Engine(self.engine, runner.factory, home=self.home).execute(self.rid, "run", profile="agy_review")
        self.assertEqual(s["status"], "PAUSED")
        self.assertEqual(s["pause_reason"], "review_mutated_workspace")
        self.assertEqual(len(seen), 1)
        self.assertFalse(seen[0]["is_real"])
        self.assertFalse(seen[0]["has_git"])
        self.assertFalse(seen[0]["has_ignored"])
        self.assertEqual(seen[0]["content"], "fixed")
        self.assertFalse(seen[0]["workdir"].exists())
        self.assertEqual((self.root / "a.txt").read_text(encoding="utf-8"), "fixed")

        # 审查后副本无法校验时按被修改处理，而不是让异常逃出引擎
        from src import git_ops
        calls = [0]

        def flaky_fingerprint(root):
            calls[0] += 1
            if calls[0] == 2:
                raise PermissionError("locked")
            return git_ops.tree_fingerprint(root)

        with patch("src.engine.tree_fingerprint", flaky_fingerprint):
            s = Engine(self.engine, runner.factory, home=self.home).execute(self.rid, "run", from_step="review")
        self.assertEqual(s["status"], "PAUSED")
        self.assertEqual(s["pause_reason"], "review_mutated_workspace")
        self.assertIsNone(s["in_flight"])
        self.assertEqual(len(seen), 2)

        # 重审不改副本时可正常完成
        s = Engine(self.engine, runner.factory, home=self.home).execute(self.rid, "run", from_step="review")
        self.assertEqual(s["status"], "DONE")
        self.assertEqual(len(seen), 3)
        self.assertFalse(seen[2]["workdir"].exists())

    def test_cli_run_outputs_compact_progress(self):
        import contextlib
        import io
        from src.cli import main

        self.init(self.task)
        self.fake.actions = [self.change("v1"), REJECT, self.change("v2"), PASS]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = main(["run", self.rid], root=self.engine, home=self.home, factory=self.fake.factory)
        self.assertEqual(code, 0)
        out = buf.getvalue()
        self.assertIn("[1/1] T1 示例任务", out)
        self.assertRegex(out, r"r1 IMPLEMENT gui_manual \.\.\. OK \(\d+\.\ds\)")
        self.assertRegex(out, r"r1 TEST unit \.\.\. OK \(\d+\.\ds\)")
        self.assertRegex(out, r"r1 REVIEW gui_manual \.\.\. REJECT \(\d+\.\ds\)")
        self.assertRegex(out, r"r2 IMPLEMENT gui_manual \.\.\. OK \(\d+\.\ds\)")
        self.assertRegex(out, r"r2 REVIEW gui_manual \.\.\. PASS \(\d+\.\ds\)")
        self.assertIn("FINAL\n", out)
        self.assertRegex(out, r"TEST full \.\.\. OK \(\d+\.\ds\)")
        # REJECT 展示摘要便于排障，PASS 保持精简不重复打印摘要
        self.assertIn("需要改动", out)
        self.assertNotIn("已独立核对", out)
        # 进度流与状态块之间有空行分隔，且不泄漏原始 tests 字典
        self.assertIn("\n\n-- DONE / FINAL --\n", out)
        self.assertNotIn("'argv'", out)

    def test_cli_run_outputs_regression_retry_and_inconclusive_control(self):
        import contextlib
        import io
        from src.cli import main

        self.prepare_regression(required=False)

        def broken():
            self.put("tests/test_app.py", "from pathlib import Path\n"
                     "if Path('a.txt').read_text() != 'fixed': raise ImportError('broken')\n")
            self.put("a.txt", "fixed")
            return "impl"

        blocked = "EVIDENCE: REGRESSION\nVERDICT: BLOCKED\nSUMMARY: 尚缺回归对照证据"
        self.fake.actions = [broken, blocked]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = main(["run", self.rid, "--profile", "codex"],
                        root=self.engine, home=self.home, factory=self.fake.factory)
        self.assertEqual(code, 2)
        out = buf.getvalue()
        self.assertIn("BLOCKED", out)
        self.assertIn("尚缺回归对照证据", out)
        self.assertIn("自动补测：审查请求回归对照证据", out)
        self.assertRegex(out, r"r1 CONTROL regression \.\.\. INCONCLUSIVE \(\d+\.\ds\)")
        self.assertIn("当前测试凭证已失效", out)
        self.assertNotIn("--from review", out)
        self.assertNotIn("'argv'", out)
        self.assertIn(str((self.folder / "T1/04_control.log").resolve()), out)
        self.assertIn(str((self.folder / "T1/03_review.md").resolve()), out)
        state = json.loads(self.state_path.read_bytes())
        control = state["tasks"]["T1"]["history"][-1]["tests"][0]["control"]
        self.assertEqual(control["outcome"], "INCONCLUSIVE")

    def test_cli_run_closes_progress_line_on_pause(self):
        import contextlib
        import io
        from src.cli import main

        self.init(self.task)
        self.fake.actions = [self.change("bad", name="b.txt")]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = main(["run", self.rid], root=self.engine, home=self.home, factory=self.fake.factory)
        self.assertEqual(code, 2)
        self.assertRegex(buf.getvalue(), r"r1 IMPLEMENT gui_manual \.\.\. PAUSED \(scope_violation\)\n")

    def test_prompt_puts_evidence_before_patch(self):
        # 构造两轮流程并同时改动生成文件 auto.lock（产生非空 stats），验证 IMPLEMENT 与 REVIEW 的段序
        self.init(self.task)

        def edit(val):
            def run():
                self.put("a.txt", val)
                self.put("auto.lock", val)
                return "done"
            return run

        self.fake.actions = [edit("v1\n"), REJECT, edit("v2\n"), PASS]
        s = self.execute()
        self.assertEqual(s["status"], "DONE")
        # calls: [0]=r1 IMPL, [1]=r1 REVIEW, [2]=r2 IMPL, [3]=r2 REVIEW
        r2_impl = self.calls[2][3]
        self.assertLess(r2_impl.index("变更统计"), r2_impl.index("当前差异"))
        self.assertLess(r2_impl.index("上次独立审查"), r2_impl.index("当前差异"))

        r2_review = self.calls[3][3]
        patch_pos = r2_review.index("当前差异")
        for heading in ("变更统计", "已验证快照", "测试 [", "上次独立审查"):
            self.assertLess(r2_review.index(heading), patch_pos, heading)
        # 完整 diff 正文出现在“当前差异”之后
        self.assertGreater(r2_review.index("diff --git a/a.txt b/a.txt"), patch_pos)

    def test_prompt_max_bytes_blocks_review_and_degrades_implement(self):
        # 1) REVIEW：diff 本身未超过 project.diff_max_bytes，但最终 prompt 超过 runner prompt_max_bytes 时应拦截
        (self.home / "config.local.toml").write_text(
            '[roles.review]\nrunner = "agy_cli"\nmodel = "gemini-4-neon-medium"\n'
            '[runners.agy_cli]\nprompt_max_bytes = 2500\n',
            encoding="utf-8",
        )
        self.configure(limit=200000)
        self.init(self.task)
        big_text = ("line-" + "x" * 60 + "\n") * 50  # 约 3.3 KB，远小于 diff_max_bytes 但超过 2500 B
        self.fake.actions = [self.change(big_text), PASS]
        s = self.execute()
        self.assertEqual(s["status"], "PAUSED")
        self.assertEqual(s["pause_reason"], "diff_too_large")
        self.assertIn("审查提示词", s["pause_detail"])
        self.assertIn("agy_cli", s["pause_detail"])
        # REVIEW runner 未被调用，避免静默截断
        self.assertEqual([c[0] for c in self.calls], ["IMPLEMENT"])

        # 放宽 prompt_max_bytes 后可正常续跑并完成
        (self.home / "config.local.toml").write_text(
            '[roles.review]\nrunner = "agy_cli"\nmodel = "gemini-4-neon-medium"\n'
            '[runners.agy_cli]\nprompt_max_bytes = 180000\n',
            encoding="utf-8",
        )
        s = self.execute()
        self.assertEqual(s["status"], "DONE")
        self.assertEqual([c[0] for c in self.calls], ["IMPLEMENT", "REVIEW"])

    def test_prompt_max_bytes_degrades_implement_then_blocks_if_still_over(self):
        # IMPLEMENT 超限时先降级为 diff --stat 重建并放行；若降级后仍超限则阻断
        (self.home / "config.local.toml").write_text(
            '[roles.implement]\nrunner = "agy_cli"\nmodel = "gemini-4-neon-medium"\n'
            '[runners.agy_cli]\nprompt_max_bytes = 2500\n',
            encoding="utf-8",
        )
        self.configure(limit=200000)
        self.init(self.task)
        big_text = ("line-" + "y" * 60 + "\n") * 50
        self.fake.actions = [self.change(big_text), REJECT, self.change(big_text + "ok\n"), PASS]
        s = self.execute()
        self.assertEqual(s["status"], "DONE")
        # r2 IMPLEMENT 应已降级为 --stat（不含完整 diff 头），且未超 2500 B
        r2_impl = self.calls[2][3]
        self.assertNotIn("diff --git a/a.txt b/a.txt", r2_impl)
        self.assertLessEqual(len(r2_impl.encode("utf-8")), 2500)

        # 极小上限导致降级后仍超限，应明确阻断且不调用 runner
        (self.home / "config.local.toml").write_text(
            '[roles.implement]\nrunner = "agy_cli"\nmodel = "gemini-4-neon-medium"\n'
            '[runners.agy_cli]\nprompt_max_bytes = 50\n',
            encoding="utf-8",
        )
        self.calls.clear()
        s2 = Engine(self.engine, self.fake.factory, home=self.home).init(self.draft, allow_dirty=True)
        self.rid = s2["run_id"]
        res = self.execute()
        self.assertEqual(res["status"], "PAUSED")
        self.assertEqual(res["pause_reason"], "diff_too_large")
        self.assertIn("实施提示词", res["pause_detail"])
        self.assertEqual(self.calls, [])

    def write_initial_app(self):
        self.put("app.py", "VALUE = 0\n")
        self.put("tests/test_app.py", "import app\nassert app.VALUE in (0, 1)\n")
        return "r1"

    def write_fixed_app(self):
        self.put("app.py", "VALUE = 1\n")
        self.put("tests/test_app.py", "import app\nassert app.VALUE == 1, 'expected 1'\n")
        return "r2"

    def write_app(self):
        self.put("app.py", "VALUE = 'good'\n")
        self.put("tests/test_app.py", "import app\nassert app.VALUE == 'good'\n")
        return "r1"

    def prepare_new_module(self, required=False):
        self.configure(test="import sys, runpy; sys.dont_write_bytecode = True; runpy.run_path('tests/test_app.py')")
        task = dict(self.task, allowed_files=["app.py", "tests/test_app.py", "auto.lock"])
        if required:
            task["regression_tests"] = ["tests/test_app.py"]
        self.init(task)

    def test_new_file_evidence_retry_uses_previous_reject_and_retires_ref(self):
        # 新增文件任务：R1 新增实现与测试但被 REJECT；R2 修复实现并收紧测试断言；R2 审查请求回归对照
        self.prepare_new_module()

        self.fake.actions = [self.write_initial_app, REJECT, self.write_fixed_app, REQUEST_CONTROL, PASS]
        s = self.execute(profile="codex")
        self.assertEqual(s["status"], "DONE")
        t = s["tasks"]["T1"]
        # R1 REJECT 记录了 last_rejected_tree 与 seq
        r1_review = next(e for e in t["history"] if e["step"] == "REVIEW" and e["verdict"] == "REJECT")
        self.assertEqual(t["last_rejected_tree"], r1_review["tree"])
        self.assertEqual(t["last_rejected_seq"], r1_review["seq"])
        self.assertEqual(t["retry_base_tree"], r1_review["tree"])
        self.assertEqual(t["retry_base_kind"], "previous_reject")
        self.assertEqual(t["retry_base_review_seq"], r1_review["seq"])
        # 对照成功复现 R1 缺陷，且审查提示词和 summary.md 均标明基准为上一轮驳回快照
        control = t["evidence"][0]["control"]
        self.assertEqual(control["base"], r1_review["tree"])
        self.assertEqual(control["base_kind"], "previous_reject")
        self.assertEqual(control["base_review_seq"], r1_review["seq"])
        self.assertEqual(control["outcome"], "OK")
        self.assertIn(f"上一轮驳回快照（审查记录 #{r1_review['seq']}）", self.calls[-1][-1])
        self.assertIn(f"上次驳回 #{r1_review['seq']}", (self.folder / "summary.md").read_text(encoding="utf-8"))
        # 结束前 ref 存在；初始化新运行后由 _retire_refs 统一清理
        old_ref = f"refs/wb/{self.rid}/T1_rejected"
        self.assertIn(old_ref, self.git("for-each-ref", "--format=%(refname)", "refs/wb/").decode())
        Engine(self.engine, self.fake.factory, home=self.home).init(self.draft, allow_dirty=True)
        self.assertNotIn(old_ref, self.git("for-each-ref", "--format=%(refname)", "refs/wb/").decode())

    def test_new_file_r2_only_modifies_impl_keeps_tree_pre_test_check(self):
        # R1 新增实现与测试并被 REJECT；R2 仅改实现（R1→R2 测试文件未变），验证测试归属校验仍按 tree_pre
        self.prepare_new_module()

        def r1_with_test():
            self.put("app.py", "def ok(): return True\nFLAG = 'v1'\n")
            self.put("tests/test_app.py",
                     "import app\nassert app.ok(), 'not ok'\n"
                     "assert app.FLAG != 'stale', 'stale flag'\n")
            return "r1"

        def r2_only_impl():
            self.put("app.py", "def ok(): return True\nFLAG = 'v2'\n")
            return "r2"

        self.fake.actions = [r1_with_test, REJECT, r2_only_impl, REQUEST_CONTROL]
        s = self.execute(profile="codex")
        self.assertEqual(s["pause_reason"], "review_blocked")
        control = s["tasks"]["T1"]["history"][-1]["tests"][0]["control"]
        self.assertEqual(control["base_kind"], "previous_reject")
        self.assertEqual(control["outcome"], "NOT_REPRODUCED")

    def test_new_file_r1_skips_auto_retry_and_preserves_tested_tree(self):
        # 纯新增文件首轮无旧实现基准：跳过自动补测，保留 tested_tree，允许人工 approve
        self.prepare_new_module()

        self.fake.actions = [self.write_app, REQUEST_CONTROL]
        s = self.execute(profile="codex")
        self.assertEqual(s["status"], "PAUSED")
        self.assertEqual(s["pause_reason"], "review_blocked")
        self.assertIn("无可对照旧实现基准", s["pause_detail"])
        self.assertIsNotNone(s["tasks"]["T1"]["tested_tree"])
        # 只跑了一次 TEST，未触发二次补测
        self.assertEqual(len([e for e in s["tasks"]["T1"]["history"] if e["step"] == "TEST"]), 1)
        # 保留凭证后可正常 approve
        approved = self.execute("approve", reason="首轮新增文件无旧实现基准，已人工核验")
        self.assertEqual(approved["status"], "READY")
        self.assertEqual(approved["tasks"]["T1"]["status"], "DONE")

    def test_only_test_or_generated_change_does_not_trigger_previous_reject_control(self):
        # R1 新增实现被 REJECT；R2 仅改动测试文件和生成文件 auto.lock，不算实现变更，跳过自动补测
        self.prepare_new_module()

        def r2_only_test_and_lock():
            self.put("tests/test_app.py", "import app\nassert app.VALUE == 'good'  # more\n")
            self.put("auto.lock", "lock-v2\n")
            return "r2"

        self.fake.actions = [self.write_app, REJECT, r2_only_test_and_lock, REQUEST_CONTROL]
        s = self.execute(profile="codex")
        self.assertEqual(s["pause_reason"], "review_blocked")
        self.assertIn("无可对照旧实现基准", s["pause_detail"])
        self.assertIsNotNone(s["tasks"]["T1"]["tested_tree"])
        self.assertEqual(len([e for e in s["tasks"]["T1"]["history"] if e["step"] == "TEST"]), 2)

    def test_existing_impl_and_explicit_regression_tests_prefer_task_start(self):
        # 1) 未声明 regression_tests 但修改了已有文件 a.txt：即使经历 R1 REJECT，R2 动态补测仍优先用 tree_pre
        self.prepare_regression(required=False)

        def r1_fix():
            self.put("a.txt", "fixed_v1")
            self.put("tests/test_app.py",
                     "from pathlib import Path\nassert Path('a.txt').read_text().startswith('fixed'), 'not fixed'\n")
            return "r1"

        def r2_fix():
            self.put("a.txt", "fixed_v2")
            return "r2"

        self.fake.actions = [r1_fix, REJECT, r2_fix, REQUEST_CONTROL, PASS]
        s = self.execute(profile="codex")
        self.assertEqual(s["status"], "DONE")
        control = s["tasks"]["T1"]["evidence"][0]["control"]
        self.assertEqual(control["base"], s["tasks"]["T1"]["tree_pre"])
        self.assertEqual(control["base_kind"], "task_start")
        self.assertIsNone(control["base_review_seq"])

        # 2) 显式声明 regression_tests 时，即使 R2 也严格用 tree_pre（先恢复干净工作区再启新运行）
        self.git("checkout", "--", "a.txt")
        (self.root / "tests/test_app.py").unlink()
        self.prepare_regression(required=True)
        self.fake.actions = [r1_fix, REJECT, r2_fix, PASS]
        s2 = self.execute(profile="codex")
        self.assertEqual(s2["status"], "DONE")
        control2 = s2["tasks"]["T1"]["evidence"][0]["control"]
        self.assertEqual(control2["base"], s2["tasks"]["T1"]["tree_pre"])
        self.assertEqual(control2["base_kind"], "task_start")

    def test_inconclusive_start_retries_rejected_impl_on_resume(self):
        self.prepare_regression(required=False)

        def fix():
            self.put("a.txt", "value=fixed")
            self.put("tests/test_app.py", "from pathlib import Path\n"
                     "value = Path('a.txt').read_text().split('=')[1]\n"
                     "assert value == 'fixed', 'wrong value'\n")
            return "fix"

        def initial():
            self.put("tests/test_app.py", "from pathlib import Path\nassert '=' in Path('a.txt').read_text()\n")
            self.put("a.txt", "value=broken")
            return "initial"

        self.fake.actions = [initial, REJECT, fix, REQUEST_CONTROL]
        # 模拟旧版只用任务起点补测，起点缺少新增字段。
        with patch.object(Engine, "_find_last_rejected", return_value=(None, None)):
            paused = self.execute(profile="codex")
        self.assertEqual(paused["status"], "PAUSED")
        task = paused["tasks"]["T1"]
        self.assertEqual(task["retry_base_kind"], "task_start")
        self.assertEqual(task["history"][-1]["tests"][0]["control"]["outcome"], "INCONCLUSIVE")
        self.fake.actions = [PASS]
        resumed = self.execute(from_step="test")
        self.assertEqual(resumed["status"], "DONE")
        task = resumed["tasks"]["T1"]
        control = task["evidence"][0]["control"]
        rejected = next(e for e in task["history"] if e.get("verdict") == "REJECT")
        self.assertEqual(control["base"], rejected["tree"])
        self.assertEqual(control["base_review_seq"], rejected["seq"])
        self.assertEqual(task["retry_base_kind"], "previous_reject")
        self.assertTrue(control["log"].endswith("_reject_control.log"))
        start_log = self.folder / control["log"].replace("_reject_control.log", "_control.log")
        reject_log = self.folder / control["log"]
        self.assertTrue(start_log.is_file())
        self.assertTrue(reject_log.is_file())
        self.assertIn("IndexError", start_log.read_text(encoding="utf-8"))
        self.assertIn("AssertionError: wrong value", reject_log.read_text(encoding="utf-8"))
        self.assertIn("AssertionError: wrong value", self.calls[-1][-1])

    def test_inconclusive_start_does_not_fallback_for_explicit_or_non_matching_cases(self):
        def initial():
            self.put("tests/test_app.py", "from pathlib import Path\nassert '=' in Path('a.txt').read_text()\n")
            self.put("a.txt", "value=broken")
            return "initial"

        def fix_index_error():
            self.put("a.txt", "value=fixed")
            self.put("tests/test_app.py", "from pathlib import Path\n"
                     "value = Path('a.txt').read_text().split('=')[1]\n"
                     "assert value == 'fixed', 'wrong value'\n")
            return "fix"

        # 1) 显式声明 regression_tests：起点退出码 1 且 INCONCLUSIVE，有驳回后实现变更也不回退
        self.prepare_regression(required=True)
        self.fake.actions = [initial, REJECT, fix_index_error]
        s1 = self.execute(profile="codex")
        self.assertEqual(s1["status"], "PAUSED")
        self.assertEqual(s1["pause_reason"], "review_blocked")
        c1 = s1["tasks"]["T1"]["history"][-1]["tests"][0]["control"]
        self.assertEqual(c1["base_kind"], "task_start")
        self.assertEqual(c1["outcome"], "INCONCLUSIVE")
        self.assertEqual(list((self.folder / "T1").glob("*_reject_control.log")), [])
        self.execute("abort", rollback=True)

        # 2) 起点退出码为 0（NOT_REPRODUCED）：即使有驳回后实现变更也不回退
        def fix_pass_on_start():
            self.put("a.txt", "value=fixed")
            self.put("tests/test_app.py", "assert True\n")
            return "fix"

        self.prepare_regression(required=False)
        self.fake.actions = [initial, REJECT, fix_pass_on_start, REQUEST_CONTROL]
        s2 = self.execute(profile="codex")
        self.assertEqual(s2["status"], "PAUSED")
        c2 = s2["tasks"]["T1"]["history"][-1]["tests"][0]["control"]
        self.assertEqual(c2["base_kind"], "task_start")
        self.assertEqual(c2["code"], 0)
        self.assertEqual(c2["outcome"], "NOT_REPRODUCED")
        self.assertEqual(list((self.folder / "T1").glob("*_reject_control.log")), [])
        self.execute("abort", rollback=True)

        # 3) 起点退出码为 2（非 1）：不回退
        def fix_exit_two_on_start():
            self.put("a.txt", "value=fixed")
            self.put("tests/test_app.py", "import sys\nfrom pathlib import Path\n"
                     "text = Path('a.txt').read_text()\n"
                     "if '=' not in text: sys.exit(2)\n"
                     "assert text == 'value=fixed', 'wrong value'\n")
            return "fix"

        self.prepare_regression(required=False)
        self.fake.actions = [initial, REJECT, fix_exit_two_on_start, REQUEST_CONTROL]
        s3 = self.execute(profile="codex")
        self.assertEqual(s3["status"], "PAUSED")
        c3 = s3["tasks"]["T1"]["history"][-1]["tests"][0]["control"]
        self.assertEqual(c3["base_kind"], "task_start")
        self.assertEqual(c3["code"], 2)
        self.assertEqual(c3["outcome"], "INCONCLUSIVE")
        self.assertEqual(list((self.folder / "T1").glob("*_reject_control.log")), [])
        self.execute("abort", rollback=True)

        # 4) 上次驳回后仅修改测试和生成文件（无实现变更）：不回退
        def initial_fixed():
            self.put("a.txt", "value=fixed")
            self.put("tests/test_app.py", "from pathlib import Path\nassert '=' in Path('a.txt').read_text()\n")
            return "initial"

        def only_test_and_generated():
            self.put("auto.lock", "lock-v2\n")
            self.put("tests/test_app.py", "from pathlib import Path\n"
                     "value = Path('a.txt').read_text().split('=')[1]\n"
                     "assert value == 'fixed', 'wrong value'\n")
            return "test_only"

        self.prepare_regression(required=False)
        self.fake.actions = [initial_fixed, REJECT, only_test_and_generated, REQUEST_CONTROL]
        s4 = self.execute(profile="codex")
        self.assertEqual(s4["status"], "PAUSED")
        c4 = s4["tasks"]["T1"]["history"][-1]["tests"][0]["control"]
        self.assertEqual(c4["base_kind"], "task_start")
        self.assertEqual(c4["outcome"], "INCONCLUSIVE")
        self.assertEqual(list((self.folder / "T1").glob("*_reject_control.log")), [])

    def test_inconclusive_start_missing_rejected_snapshot_reports_context_and_clears_evidence(self):
        from src.git_ops import Snapshots

        self.prepare_regression(required=False)
        start_tree = json.loads(self.state_path.read_bytes())["tree_run_start"]

        def initial():
            self.put("tests/test_app.py", "from pathlib import Path\nassert '=' in Path('a.txt').read_text()\n")
            self.put("a.txt", "value=broken")
            return "initial"

        def fix():
            self.put("a.txt", "value=fixed")
            self.put("tests/test_app.py", "from pathlib import Path\n"
                     "value = Path('a.txt').read_text().split('=')[1]\n"
                     "assert value == 'fixed', 'wrong value'\n")
            return "fix"

        self.fake.actions = [initial, REJECT, fix, REQUEST_CONTROL]
        orig_exists = Snapshots.tree_exists
        with patch.object(Snapshots, "tree_exists",
                          side_effect=lambda snap, tree: tree == start_tree and orig_exists(snap, tree),
                          autospec=True):
            paused = self.execute(profile="codex")
        self.assertEqual(paused["status"], "PAUSED")
        self.assertEqual(paused["pause_reason"], "review_blocked")
        task = paused["tasks"]["T1"]
        self.assertIsNone(task["tested_tree"])
        control = task["history"][-1]["tests"][0]["control"]
        self.assertEqual(control["base_kind"], "task_start")
        self.assertEqual(control["outcome"], "INCONCLUSIVE")
        self.assertIn(control["log"], paused["pause_detail"])
        self.assertIn("上一轮驳回快照已不存在", paused["pause_detail"])
        with self.assertRaises(ValueError):
            self.execute("approve", reason="已进入补测，凭证应已失效")
        self.assertEqual(Engine._baseline_label("previous_reject", None), "上次驳回快照")
        self.assertEqual(Engine._baseline_label("previous_reject", 3), "上次驳回快照 #3")

    def test_legacy_paused_state_recovers_previous_reject_and_persists_baseline(self):
        # 模拟旧版引擎留下的暂停状态（无 last_rejected_tree / retry_base_tree 字段）
        self.prepare_new_module()

        pause = "VERDICT: BLOCKED\nSUMMARY: 暂停"
        self.fake.actions = [self.write_initial_app, REJECT, self.write_fixed_app, pause]
        s = self.execute(profile="codex")
        self.assertEqual(s["status"], "PAUSED")
        # 手工改写 state.json 为旧版结构：清空 tested_tree、移除新字段、写入旧版 retry_evidence_tree/retry_tests
        state = json.loads(self.state_path.read_bytes())
        t = state["tasks"]["T1"]
        cand_tree = t["tested_tree"]
        r1_tree = t.pop("last_rejected_tree")
        r1_seq = t.pop("last_rejected_seq")
        t.pop("retry_base_tree", None)
        t.pop("retry_base_kind", None)
        t.pop("retry_base_review_seq", None)
        t["tested_tree"] = None
        t["retry_evidence_tree"] = cand_tree
        t["retry_tests"] = ["tests/test_app.py"]
        state["current_step"] = "TEST"
        self.state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")

        # 恢复 --from test：从 history 找回 R1 驳回快照并完成对照与复审
        self.fake.actions = [PASS]
        resumed = self.execute(from_step="test")
        self.assertEqual(resumed["status"], "DONE")
        t2 = resumed["tasks"]["T1"]
        self.assertEqual(t2["retry_base_tree"], r1_tree)
        self.assertEqual(t2["retry_base_kind"], "previous_reject")
        self.assertEqual(t2["retry_base_review_seq"], r1_seq)
        self.assertEqual(t2["evidence"][0]["control"]["base"], r1_tree)
        self.assertEqual(t2["evidence"][0]["control"]["outcome"], "OK")

    def test_missing_rejected_tree_and_rollback_history_isolation(self):
        # 1) 旧驳回快照对象已不存在时明确报错，不得静默改用 tree_pre
        self.prepare_new_module()

        self.fake.actions = [self.write_app, REQUEST_CONTROL]
        # 先在状态中伪造一条指向不存在 tree 对象的历史 REJECT，再走正常执行
        state = json.loads(self.state_path.read_bytes())
        state["tasks"]["T1"]["history"].append(
            dict(seq=0, step="REVIEW", round=1, duration_sec=0, result="OK",
                 failure_class="review_rejected", verdict="REJECT", tree="f" * 40))
        self.state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        s = self.execute(profile="codex")
        self.assertEqual(s["pause_reason"], "review_blocked")
        self.assertIn("上一轮驳回快照已不存在", s["pause_detail"])
        self.assertIsNotNone(s["tasks"]["T1"]["tested_tree"])
        self.execute("abort", rollback=True)

        # 2) 回滚后历史仍含回滚前 REJECT，不得跨 ROLLBACK 复用旧快照
        self.prepare_new_module()
        self.fake.actions = [self.write_app, REJECT, "WAIT"]
        s_rej = self.execute(profile="codex")
        self.assertEqual(s_rej["tasks"]["T1"]["round"], 2)
        self.execute("rollback")
        # 回滚后重新实施首轮并收到 EVIDENCE: REGRESSION：应视作无有效驳回快照而跳过自动补测
        self.fake.actions = [self.write_app, REQUEST_CONTROL]
        s_after = self.execute()
        self.assertEqual(s_after["pause_reason"], "review_blocked")
        self.assertIn("无可对照旧实现基准", s_after["pause_detail"])
        self.assertIsNotNone(s_after["tasks"]["T1"]["tested_tree"])
        self.assertIsNone(s_after["tasks"]["T1"].get("retry_base_tree"))
        self.execute("abort", rollback=True)

        # 3) T1 曾被驳回并完成后进入 T2，再执行 rollback --to-start：重启 T1 不得复用旧驳回快照
        self.configure(test="import sys, runpy; sys.dont_write_bytecode = True; runpy.run_path('tests/test_app.py')")
        t1 = dict(self.task, id="T1", allowed_files=["app.py", "tests/test_app.py", "auto.lock"])
        t2 = dict(self.task, id="T2", allowed_files=["a.txt"])
        self.init(t1, t2)
        self.fake.actions = [self.write_initial_app, REJECT, self.write_fixed_app, PASS, "WAIT"]
        s_t2 = self.execute(profile="codex")
        self.assertEqual(s_t2["current_task_index"], 1)
        self.execute("rollback", to_start=True)
        self.fake.actions = [self.write_app, REQUEST_CONTROL]
        s_restarted = self.execute()
        self.assertEqual(s_restarted["pause_reason"], "review_blocked")
        self.assertIn("无可对照旧实现基准", s_restarted["pause_detail"])
        self.assertIsNotNone(s_restarted["tasks"]["T1"]["tested_tree"])
        self.assertIsNone(s_restarted["tasks"]["T1"].get("retry_base_tree"))

    def test_persisted_retry_base_survives_interrupted_control_and_legacy_control_renders(self):
        # 1) 补测对照进程异常中断后确认恢复，仍复用持久化的 retry_base_tree 并完成
        from src import context as ctx, engine as eng_mod, report
        self.prepare_new_module()

        real_run_test = eng_mod.run_test
        interrupted = [False]

        def flaky_run_test(argv, workspace, timeout, log):
            if workspace != self.root and not interrupted[0]:
                interrupted[0] = True
                raise OSError("simulated control crash")
            return real_run_test(argv, workspace, timeout, log)

        self.fake.actions = [self.write_initial_app, REJECT, self.write_fixed_app, REQUEST_CONTROL]
        with patch("src.engine.run_test", side_effect=flaky_run_test):
            paused = self.execute(profile="codex")
        self.assertEqual(paused["pause_reason"], "interrupted_external")
        persisted_base = paused["tasks"]["T1"]["retry_base_tree"]
        self.assertIsNotNone(persisted_base)
        self.assertEqual(paused["tasks"]["T1"]["retry_base_kind"], "previous_reject")
        # 确认中断恢复后，仍使用同一持久化基准完成对照并 PASS
        self.fake.actions = [PASS]
        s = self.execute(reason="已确认原对照进程停止")
        self.assertEqual(s["status"], "DONE")
        self.assertEqual(s["tasks"]["T1"]["evidence"][0]["control"]["base"], persisted_base)
        self.assertEqual(s["tasks"]["T1"]["evidence"][0]["control"]["base_kind"], "previous_reject")

        # 2) 验证旧版 control 记录（无 base_kind / base_review_seq / outcome / synced_files / removed_files）能被正常读取
        from src.cli import show
        import io
        legacy_state = json.loads(self.state_path.read_bytes())
        t_legacy = legacy_state["tasks"]["T1"]
        for container in (t_legacy["evidence"],
                          *(e.get("tests", []) for e in t_legacy["history"])):
            for item in container:
                if ctrl := item.get("control"):
                    ctrl.pop("base_kind", None)
                    ctrl.pop("base_review_seq", None)
                    ctrl.pop("outcome", None)
                    ctrl.pop("synced_files", None)
                    ctrl.pop("removed_files", None)
        md = report.summary(legacy_state, "DONE")
        self.assertIn(f"起点 {persisted_base}", md)
        prompt, _ = ctx.build(self.engine, self.folder, "review", "prompts/review.md",
                              legacy_state, self.task, {"unit": ["echo"]}, b"", b"", "")
        self.assertIn("新版测试叠加在起点代码上", prompt)
        buf = io.StringIO()
        show(legacy_state, home=self.home, show_lock=False, stream=buf)
        self.assertIn("DONE", buf.getvalue())

    def test_dual_directory_run_keeps_engine_source_unchanged(self):
        def snapshot_tree(root: Path):
            return {
                p.relative_to(root).as_posix(): (None if p.is_dir() else p.read_bytes())
                for p in sorted(root.rglob("*"))
            }

        (self.home / "config.local.toml").write_text(
            '[roles.implement]\nrunner = "gui_manual"\nmodel = "local-override"\n',
            encoding="utf-8",
        )
        before = snapshot_tree(self.engine)
        self.init(self.task)
        self.fake.actions = [self.change("v1"), PASS]
        state = self.execute()
        self.assertEqual(state["status"], "DONE")
        self.assertEqual(self.calls[0][2], "local-override")
        self.assertEqual(snapshot_tree(self.engine), before)
        self.assertTrue((self.home / "runs" / self.rid / "summary.md").is_file())
        self.assertTrue((self.home / "data/history.jsonl").is_file())

    def test_previous_reject_control_removes_renamed_old_test(self):
        # R1 新增实现和 test_old.py 被驳回；R2 改实现并将测试改名为弱断言 test_app.py，
        # 对照副本必须移除 test_old.py，避免残留旧测试误触发伪回归证据。
        self.configure(
            test="import pathlib, runpy, sys; sys.dont_write_bytecode = True; "
                 "[runpy.run_path(str(p)) for p in sorted(pathlib.Path('tests').glob('test_*.py'))]"
        )
        task = dict(self.task, allowed_files=["app.py", "tests/test_old.py", "tests/test_app.py"])
        self.init(task)

        def r1_old_test():
            self.put("app.py", "VALUE = 0\n")
            self.put("tests/test_old.py",
                     "from pathlib import Path\nimport app\n"
                     "assert app.VALUE == 0 and not Path('tests/test_app.py').exists(), 'stale old test'\n")
            return "r1"

        def r2_rename_weak_test():
            self.put("app.py", "VALUE = 1\n")
            (self.root / "tests/test_old.py").unlink()
            self.put("tests/test_app.py", "import app\nassert app.VALUE in (0, 1)\n")
            return "r2"

        self.fake.actions = [r1_old_test, REJECT, r2_rename_weak_test, REQUEST_CONTROL]
        s = self.execute(profile="codex")
        self.assertEqual(s["pause_reason"], "review_blocked")
        control = s["tasks"]["T1"]["history"][-1]["tests"][0]["control"]
        self.assertEqual(control["base_kind"], "previous_reject")
        self.assertEqual(control["outcome"], "NOT_REPRODUCED")
        self.assertEqual(control["files"], ["tests/test_app.py"])
        self.assertEqual(control["synced_files"], ["tests/test_app.py"])
        self.assertEqual(control["removed_files"], ["tests/test_old.py"])

    def test_previous_reject_control_syncs_reverted_test_and_renamed_fixture(self):
        discover = (
            "import pathlib, runpy, sys; sys.dont_write_bytecode = True; "
            "[runpy.run_path(str(p)) for p in sorted(pathlib.Path('tests').glob('test_*.py'))]"
        )
        # 场景 A：已有测试首轮被改写、次轮恢复至任务起点原状，对照副本不得残留首轮旧断言
        base_existing = "from pathlib import Path\nassert Path('a.txt').exists()\n"
        self.put("tests/test_existing.py", base_existing)
        self.commit()
        self.configure(test=discover)
        task_a = dict(self.task, allowed_files=["app.py", "tests/test_existing.py", "tests/test_app.py"])
        self.init(task_a)

        def r1_edit_existing():
            self.put("app.py", "VALUE = 0\n")
            self.put("tests/test_existing.py",
                     "from pathlib import Path\n"
                     "assert not Path('tests/test_app.py').exists(), 'stale r1 assertion'\n")
            return "r1"

        def r2_revert_existing_and_add_weak():
            self.put("app.py", "VALUE = 1\n")
            self.put("tests/test_existing.py", base_existing)
            self.put("tests/test_app.py", "import app\nassert app.VALUE in (0, 1)\n")
            return "r2"

        self.fake.actions = [r1_edit_existing, REJECT, r2_revert_existing_and_add_weak, REQUEST_CONTROL]
        s_a = self.execute(profile="codex")
        self.assertEqual(s_a["pause_reason"], "review_blocked")
        control_a = s_a["tasks"]["T1"]["history"][-1]["tests"][0]["control"]
        self.assertEqual(control_a["base_kind"], "previous_reject")
        self.assertEqual(control_a["outcome"], "NOT_REPRODUCED")
        self.assertEqual(control_a["files"], ["tests/test_app.py"])
        self.assertEqual(control_a["synced_files"], ["tests/test_app.py", "tests/test_existing.py"])
        self.assertEqual(control_a["removed_files"], [])
        self.execute("abort", rollback=True)

        # 场景 B：测试夹具数据文件改名，对照副本须同步删除旧夹具并复制新夹具
        task_b = dict(self.task, allowed_files=[
            "app.py", "tests/data_old.txt", "tests/data_new.txt", "tests/test_app.py",
        ])
        self.init(task_b)

        def r1_with_fixture():
            self.put("app.py", "VALUE = 0\n")
            self.put("tests/data_old.txt", "ok\n")
            self.put("tests/test_app.py",
                     "from pathlib import Path\nimport app\n"
                     "assert Path('tests/data_old.txt').read_text().strip() == 'ok'\n"
                     "assert app.VALUE in (0, 1)\n")
            return "r1"

        def r2_rename_fixture():
            self.put("app.py", "VALUE = 1\n")
            (self.root / "tests/data_old.txt").unlink()
            self.put("tests/data_new.txt", "ok\n")
            self.put("tests/test_app.py",
                     "from pathlib import Path\nimport app\n"
                     "assert Path('tests/data_new.txt').exists(), 'missing fixture'\n"
                     "assert Path('tests/data_new.txt').read_text().strip() == 'ok'\n"
                     "assert app.VALUE in (0, 1)\n")
            return "r2"

        self.fake.actions = [r1_with_fixture, REJECT, r2_rename_fixture, REQUEST_CONTROL]
        s_b = self.execute(profile="codex")
        self.assertEqual(s_b["pause_reason"], "review_blocked")
        control_b = s_b["tasks"]["T1"]["history"][-1]["tests"][0]["control"]
        self.assertEqual(control_b["base_kind"], "previous_reject")
        self.assertEqual(control_b["outcome"], "NOT_REPRODUCED")
        self.assertEqual(control_b["files"], ["tests/test_app.py"])
        self.assertEqual(control_b["synced_files"], ["tests/test_app.py", "tests/data_new.txt"])
        self.assertEqual(control_b["removed_files"], ["tests/data_old.txt"])
        persisted = json.loads(self.state_path.read_bytes())
        persisted_ctrl = persisted["tasks"]["T1"]["history"][-1]["tests"][0]["control"]
        self.assertEqual(persisted_ctrl["synced_files"], ["tests/test_app.py", "tests/data_new.txt"])
        self.assertEqual(persisted_ctrl["removed_files"], ["tests/data_old.txt"])

    def test_review_auto_folds_oversized_data_keeps_small_and_code_inline(self):
        self.configure(limit=40000)
        task = dict(self.task, allowed_files=["a.txt", "small.json", "big.json"])
        self.init(task)
        big_payload = json.dumps({"rows": ["x" * 100 for _ in range(420)]}, indent=2) + "\n"

        def edit():
            self.put("a.txt", "updated code\n")
            self.put("small.json", '{"small": 1}\n')
            self.put("big.json", big_payload)
            return "done"

        self.fake.actions = [edit, PASS]
        s = self.execute()
        self.assertEqual(s["status"], "DONE")
        review_prompt = self.calls[1][3]
        self.assertIn("已自动折叠的数据差异", review_prompt)
        self.assertIn("hash_source=git_blob", review_prompt)
        self.assertIn('"path": "big.json"', review_prompt)
        self.assertNotIn("diff --git a/big.json", review_prompt)
        self.assertIn("diff --git a/a.txt", review_prompt)
        self.assertIn("diff --git a/small.json", review_prompt)

        review_event = next(e for e in s["tasks"]["T1"]["history"] if e["step"] == "REVIEW")
        self.assertEqual([item["path"] for item in review_event["folded_files"]], ["big.json"])
        self.assertEqual(review_event["folded_files"][0]["status"], "A")
        self.assertEqual(review_event["folded_files"][0]["hash_source"], "git_blob")
        patch_file = (self.folder / review_event["output"]).with_suffix(".patch").read_text(encoding="utf-8")
        self.assertIn("已自动折叠的数据差异", patch_file)
        self.assertNotIn("diff --git a/big.json", patch_file)
        self.assertIn("diff --git a/a.txt", patch_file)

    def test_review_exact_limit_does_not_fold_and_scope_beats_fold(self):
        big_payload = json.dumps({"rows": ["v" * 100 for _ in range(360)]}, indent=2) + "\n"
        task = dict(self.task, allowed_files=["exact.json"])
        self.configure(limit=200000)
        s0 = self.init(task)
        self.put("exact.json", big_payload)
        from src.git_ops import Repository, Snapshots
        snap = Snapshots(Repository(self.root), self.folder, 1)
        exact_tree = snap.snapshot()
        exact_diff_len = len(snap.patch(s0["tree_run_start"], exact_tree, ["auto.lock"])[0])
        snap.rollback(s0["tree_run_start"], Repository(self.root).baseline())
        self.execute("abort")

        # 差异字节数恰好等于 diff_max_bytes 时不应折叠
        self.configure(limit=exact_diff_len)
        self.init(task)
        self.fake.actions = [self.change(big_payload, "exact.json"), PASS]
        s1 = self.execute()
        self.assertEqual(s1["status"], "DONE")
        self.assertNotIn("已自动折叠的数据差异", self.calls[-1][3])
        review_event = next(e for e in s1["tasks"]["T1"]["history"] if e["step"] == "REVIEW")
        self.assertNotIn("folded_files", review_event)

        # 越界的大型 JSON 必须优先触发 scope_violation，不得绕过白名单
        (self.root / "exact.json").unlink()
        self.configure(limit=20000)
        self.init(dict(self.task, allowed_files=["a.txt"]))
        self.fake.actions = [self.change(big_payload, "outside.json")]
        s2 = self.execute()
        self.assertEqual(s2["status"], "PAUSED")
        self.assertEqual(s2["pause_reason"], "scope_violation")

    def test_review_prompt_max_bytes_folds_data_and_blocks_if_summary_over(self):
        (self.home / "config.local.toml").write_text(
            '[roles.review]\nrunner = "agy_cli"\nmodel = "gemini-4-neon-medium"\n'
            '[runners.agy_cli]\nprompt_max_bytes = 20000\n',
            encoding="utf-8",
        )
        self.configure(limit=200000)
        task = dict(self.task, allowed_files=["a.txt", "big.json"])
        self.init(task)
        big_payload = json.dumps({"rows": ["p" * 100 for _ in range(380)]}, indent=2) + "\n"

        def edit():
            self.put("a.txt", "small change\n")
            self.put("big.json", big_payload)
            return "done"

        self.fake.actions = [edit, PASS]
        s = self.execute()
        self.assertEqual(s["status"], "DONE")
        review_prompt = self.calls[1][3]
        self.assertIn("已自动折叠的数据差异", review_prompt)
        self.assertLessEqual(len(review_prompt.encode("utf-8")), 20000)

        # 折叠摘要本身超过 diff_max_bytes 时必须暂停，不得无限截断
        self.commit()
        self.configure(limit=300)
        self.init(dict(self.task, allowed_files=["big2.json"]))
        self.fake.actions = [self.change(big_payload, "big2.json"), PASS]
        s2 = self.execute()
        self.assertEqual(s2["status"], "PAUSED")
        self.assertEqual(s2["pause_reason"], "diff_too_large")

    def test_review_resumes_paused_diff_too_large_and_manual_packet_shows_folded(self):
        from src.runners import make_runner
        self.configure(limit=20000)
        task = dict(self.task, allowed_files=["a.txt", "big.json"])
        self.init(task)
        big_payload = json.dumps({"rows": ["m" * 100 for _ in range(400)]}, indent=2) + "\n"

        def edit():
            self.put("a.txt", "note\n")
            self.put("big.json", big_payload)
            return "done"

        # 模拟旧版引擎已停在 PAUSED / REVIEW / diff_too_large 的历史运行状态
        self.fake.actions = [edit, "WAIT"]
        s = self.execute()
        self.assertEqual(s["status"], "WAITING_MANUAL")
        state = json.loads(self.state_path.read_bytes())
        state.update(status="PAUSED", current_step="REVIEW", pause_reason="diff_too_large",
                     pause_detail="审查正文 45000 字节", manual_pending=None, post=None)
        rev = state["tasks"]["T1"]["history"].pop()
        state["tasks"]["T1"]["seq"] -= 1
        (self.folder / rev["prompt"]).unlink()
        (self.folder / rev["output"]).with_suffix(".patch").unlink()
        self.state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        # 恢复旧运行且使用手工审查渠道：应自动折叠并把一致证据写入 manual_packet.md
        s2 = Engine(self.engine, make_runner, home=self.home).execute(self.rid)
        self.assertEqual(s2["status"], "WAITING_MANUAL")
        packet = Path(s2["manual_pending"]["packet"]).read_text(encoding="utf-8")
        self.assertIn("已自动折叠的数据差异", packet)
        self.assertIn('"path": "big.json"', packet)
        self.assertNotIn("diff --git a/big.json", packet)
        (self.folder / s2["manual_pending"]["output"]).write_text(PASS, encoding="utf-8")
        s3 = Engine(self.engine, make_runner, home=self.home).execute(self.rid)
        self.assertEqual(s3["status"], "DONE")

    def test_review_folded_modified_file_in_agy_copy_allows_blocked_and_records_both_hashes(self):
        import hashlib
        before_json = json.dumps({"rows": ["0" * 100 for _ in range(360)]}, indent=2) + "\n"
        after_json = json.dumps({"rows": ["1" * 100 for _ in range(360)]}, indent=2) + "\n"
        self.put("data.json", before_json)
        self.commit()
        (self.home / "config.local.toml").write_text(
            '[roles.review]\nrunner = "agy_cli"\nmodel = "gemini-4-neon-medium"\n',
            encoding="utf-8",
        )
        self.configure(limit=20000)
        task = dict(self.task, allowed_files=["data.json"])
        self.init(task)

        seen = {}
        orig_run = self.fake.run

        def inspect_copy(prompt, workdir, output_file, model, timeout_sec, step):
            if step == "REVIEW":
                seen["has_git"] = (workdir / ".git").exists()
                seen["data_exists"] = (workdir / "data.json").is_file()
            return orig_run(prompt, workdir, output_file, model, timeout_sec, step)

        self.fake.run = inspect_copy
        self.fake.actions = [
            self.change(after_json, "data.json"),
            "审查副本无旧版本历史，无法核对修改差异\nVERDICT: BLOCKED\nSUMMARY: 缺少旧版本差异证据",
        ]
        s = self.execute()
        self.assertEqual(s["status"], "PAUSED")
        self.assertEqual(s["pause_reason"], "review_blocked")
        self.assertFalse(seen["has_git"])
        self.assertTrue(seen["data_exists"])
        review_event = next(e for e in s["tasks"]["T1"]["history"] if e["step"] == "REVIEW")
        meta = review_event["folded_files"][0]
        self.assertEqual(meta["status"], "M")
        self.assertEqual(meta["before_sha256"], hashlib.sha256(before_json.encode()).hexdigest())
        self.assertEqual(meta["after_sha256"], hashlib.sha256(after_json.encode()).hexdigest())
        # 校验真实审查模板已包含自动折叠数据文件的只读与 BLOCKED 约束
        real_template = (ENGINE_ROOT / "prompts/review.md").read_text(encoding="utf-8")
        self.assertIn("已自动折叠的数据差异", real_template)
        self.assertIn("hash_source=git_blob", real_template)
        self.assertIn("BLOCKED", real_template)

    def test_review_rename_data_file_with_new_large_json_only_folds_new_file(self):
        rows = [f'  "{"r" * 90}-{i:04d}"' for i in range(800)]
        original_json = "[\n" + ",\n".join(rows) + "\n]\n"
        self.put("a.json", original_json)
        self.commit()
        self.configure(limit=40000)
        task = dict(self.task, allowed_files=["a.json", "b.json", "c.json"])
        self.init(task)
        new_big = json.dumps({"rows": ["c" * 100 for _ in range(460)]}, indent=2) + "\n"

        # 场景 1：大型 JSON 纯改名 + 新增大型 JSON，仅折叠新增文件，重命名保持紧凑内联
        def rename_and_add():
            (self.root / "a.json").rename(self.root / "b.json")
            self.put("c.json", new_big)
            return "done"

        self.fake.actions = [rename_and_add, PASS]
        s = self.execute()
        self.assertEqual(s["status"], "DONE")
        review_prompt = self.calls[1][3]
        self.assertIn("rename from a.json", review_prompt)
        self.assertIn("rename to b.json", review_prompt)
        self.assertNotIn("diff --git a/c.json", review_prompt)
        review_event = next(e for e in s["tasks"]["T1"]["history"] if e["step"] == "REVIEW")
        self.assertEqual([item["path"] for item in review_event["folded_files"]], ["c.json"])

        # 场景 2：大型 JSON 改名并小幅修改内容 + 新增大型 JSON，同样不误拆重命名
        self.commit()
        self.init(dict(self.task, allowed_files=["b.json", "d.json", "e.json"]))

        def rename_modify_and_add():
            (self.root / "b.json").unlink()
            modified_rows = list(rows)
            modified_rows[0] = '  "edited-first-row"'
            self.put("d.json", "[\n" + ",\n".join(modified_rows) + "\n]\n")
            self.put("e.json", new_big)
            return "done"

        self.fake.actions = [rename_modify_and_add, PASS]
        s2 = self.execute()
        self.assertEqual(s2["status"], "DONE")
        review_prompt2 = self.calls[-1][3]
        self.assertIn("rename from b.json", review_prompt2)
        self.assertIn("rename to d.json", review_prompt2)
        self.assertIn("edited-first-row", review_prompt2)
        self.assertNotIn("diff --git a/e.json", review_prompt2)
        review_event2 = next(e for e in s2["tasks"]["T1"]["history"] if e["step"] == "REVIEW")
        self.assertEqual([item["path"] for item in review_event2["folded_files"]], ["e.json"])

    def test_review_folded_budget_counts_exact_serialized_section(self):
        from src import context as ctx
        from src.git_ops import Repository, Snapshots

        big_payload = json.dumps({"rows": ["b" * 100 for _ in range(380)]}, indent=2) + "\n"
        task = dict(self.task, allowed_files=["big.json"])
        self.configure(limit=200000)
        s0 = self.init(task)
        self.put("big.json", big_payload)
        snap = Snapshots(Repository(self.root), self.folder, 1)
        tree = snap.snapshot()
        cands = snap.fold_candidates(s0["tree_run_start"], tree, ["auto.lock"])
        _, _, folded_stat, folded_meta = snap.patch_with_folded(
            s0["tree_run_start"], tree, ["auto.lock"], cands)
        folded_text = ctx.format_folded(folded_stat, folded_meta)
        raw_text_len = len(folded_text.encode("utf-8"))
        section_len = len(f"已自动折叠的数据差异\n\n{folded_text}\n".encode("utf-8"))
        self.assertGreater(section_len, raw_text_len)
        snap.rollback(s0["tree_run_start"], Repository(self.root).baseline())
        self.execute("abort")

        # 上限仅够纯正文而不含标题与换行时必须暂停
        self.configure(limit=raw_text_len)
        self.init(task)
        self.fake.actions = [self.change(big_payload, "big.json"), PASS]
        s1 = self.execute()
        self.assertEqual(s1["status"], "PAUSED")
        self.assertEqual(s1["pause_reason"], "diff_too_large")

        # 提高到恰好等于实际序列化字节数时可正常通过，且落盘补丁长度严格不超上限
        self.configure(limit=section_len)
        s2 = self.execute()
        self.assertEqual(s2["status"], "DONE")
        review_event = next(e for e in s2["tasks"]["T1"]["history"] if e["step"] == "REVIEW")
        patch_bytes = (self.folder / review_event["output"]).with_suffix(".patch").read_bytes()
        self.assertEqual(len(patch_bytes), section_len)

    def test_review_folded_budget_includes_generated_stats(self):
        from src import context as ctx
        from src.git_ops import Repository, Snapshots

        big_payload = json.dumps({"rows": ["s" * 100 for _ in range(380)]}, indent=2) + "\n"
        task = dict(self.task, allowed_files=["big.json"])
        self.configure(limit=200000)
        s0 = self.init(task)
        self.put("auto.lock", "lock-v1\n")
        self.put("big.json", big_payload)
        snap = Snapshots(Repository(self.root), self.folder, 1)
        tree = snap.snapshot()
        cands = snap.fold_candidates(s0["tree_run_start"], tree, ["auto.lock"])
        body, stats, folded_stat, folded_meta = snap.patch_with_folded(
            s0["tree_run_start"], tree, ["auto.lock"], cands)
        folded_text = ctx.format_folded(folded_stat, folded_meta)
        without_stats = len(ctx.serialize_folded_patch(body, b"", folded_text))
        with_stats = len(ctx.serialize_folded_patch(body, stats, folded_text))
        self.assertGreater(with_stats, without_stats)
        snap.rollback(s0["tree_run_start"], Repository(self.root).baseline())
        self.execute("abort")

        def edit():
            self.put("auto.lock", "lock-v1\n")
            self.put("big.json", big_payload)
            return "done"

        # 预算不含 generated_files 统计段时必须暂停
        self.configure(limit=without_stats)
        self.init(task)
        self.fake.actions = [edit, PASS]
        s1 = self.execute()
        self.assertEqual(s1["status"], "PAUSED")
        self.assertEqual(s1["pause_reason"], "diff_too_large")

        # 预算恰好等于含 stats 的实际补丁字节数时通过
        self.configure(limit=with_stats)
        s2 = self.execute()
        self.assertEqual(s2["status"], "DONE")
        review_event = next(e for e in s2["tasks"]["T1"]["history"] if e["step"] == "REVIEW")
        patch_bytes = (self.folder / review_event["output"]).with_suffix(".patch").read_bytes()
        self.assertEqual(len(patch_bytes), with_stats)
