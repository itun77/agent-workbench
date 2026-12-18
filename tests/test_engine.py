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
        self.engine = self.base / "workbench"
        for folder in ["projects", "prompts"]:
            (self.engine / folder).mkdir(parents=True)
        for role in ("implement", "review"):
            (self.engine / f"prompts/{role}.md").write_text("HEADER " + role, encoding="utf-8")
        shutil.copyfile(ENGINE_ROOT / "config.toml", self.engine / "config.toml")
        self.config = self.engine / "projects/demo.toml"
        self.configure()
        self.draft = self.base / "input.json"
        self.task = dict(id="T9", title="修改 a", goal="实现功能", allowed_files=["a.txt"],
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
        s = Engine(self.engine, self.fake.factory).init(self.draft)
        self.rid = s["run_id"]
        self.folder = self.engine / "runs" / self.rid
        self.state_path = self.folder / "state.json"
        self.history = self.engine / "data/history.jsonl"
        self.lock = self.root / ".git/wb.lock"
        return s

    def execute(self, action="run", **kwargs):
        return Engine(self.engine, self.fake.factory).execute(self.rid, action, **kwargs)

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
        self.assertTrue(statistics(self.engine, "demo"))
        self.assertFalse(statistics(self.engine, "unrelated"))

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
        self.assertEqual(s["tasks"]["T9"]["round"], 3)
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
        self.assertTrue((self.folder / "T9/01_impl.log").exists())
        with self.assertRaises(Busy):
            Engine(self.engine).init(self.draft)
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
        self.assertEqual(sum(e["step"] == "TEST" for e in s["tasks"]["T9"]["history"]), 2)

    def test_rollback_restarts_without_reusing_numbers(self):
        self.init()
        self.fake.actions = [self.change("oops", "other.txt")]
        self.execute()
        self.assertEqual(self.execute("rollback")["pause_reason"], "rolled_back")
        self.assertFalse((self.root / "other.txt").exists())
        self.fake.actions = ["nothing"]
        self.assertEqual(self.execute()["pause_reason"], "no_changes")
        self.assertTrue((self.folder / "T9/01_impl.log").exists())
        self.assertTrue((self.folder / "T9/02_impl.log").exists())
        with self.assertRaises(ValueError):
            self.execute("approve", reason=" ")
        s = self.execute("approve", reason="接受空任务")
        self.assertEqual(s["tasks"]["T9"]["status"], "DONE")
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
        self.assertEqual(s["task_order"], ["T9", "R1"])
        self.assertEqual(s["tasks"]["R1"]["tree_pre"], s["tasks"]["T9"]["done_tree"])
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
        self.assertEqual(len([e for e in s["tasks"]["T9"]["history"] if e["step"] == "TEST"]), 2)
        self.put("fail.local", "yes")
        s = self.execute(from_step="test")
        self.assertEqual(s["pause_reason"], "max_revisions")
        self.assertIsNone(s["tasks"]["T9"]["tested_tree"])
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
        self.assertEqual(s["task_order"], ["T9"])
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
        self.assertTrue((self.folder / "T9/04_test_unit.log").exists())
        self.assertTrue((self.folder / "T9/03_review.md").exists())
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
        self.assertEqual(s["tasks"]["T2"]["tree_pre"], s["tasks"]["T9"]["done_tree"])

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
        self.assertEqual(pending["tasks"]["T9"]["seq"], 4)
        artifacts = {p: p.read_bytes() for p in (self.folder / "T9").iterdir()}
        self.assertIn("half", self.calls[1][-1])
        s = self.execute("rollback", to_start=True)
        self.assertEqual(s["backup_seq"], 1)
        self.assertEqual(s["tasks"]["T9"]["status"], "PENDING")
        self.assertEqual(s["tasks"]["T9"]["seq"], pending["tasks"]["T9"]["seq"])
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
            self.assertEqual(s["tasks"]["T9"]["status"], "DONE")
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
        events = s["tasks"]["T9"]["history"]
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
            Engine(self.engine).execute(self.rid)
        self.assertEqual(json.loads(self.state_path.read_bytes())["status"], "READY")

    def test_cli_exit_codes_and_no_duplicate_on_completion(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from src.cli import main
        self.init()
        self.fake.actions = ["WAIT"]
        def invoke(*args):
            with redirect_stdout(StringIO()):
                return main(list(args), root=self.engine, factory=self.fake.factory)

        self.assertEqual(invoke("run", self.rid), 3)
        self.assertEqual(invoke("status", self.rid), 0)
        self.assertEqual(invoke("run", self.rid), 2)
        self.assertEqual(invoke("abort", self.rid), 0)
        self.assertEqual(invoke("run", self.rid), 0)
        self.assertEqual(len(self.history.read_text(encoding="utf-8").splitlines()), 1)

    def prepare_regression(self, required=True):
        self.configure(test="import runpy; runpy.run_path('tests/test_value.py')")
        task = dict(self.task, allowed_files=["a.txt", "tests/test_value.py"])
        if required:
            task["regression_tests"] = ["tests/test_value.py"]
        self.init(task)

    def write_fix(self):
        self.put("tests/test_value.py", "from pathlib import Path\n"
                 "assert Path('a.txt').read_text() == 'fixed', 'expected fixed'\n")
        self.put("a.txt", "fixed")
        return "私有实施日志"

    def test_wb3_profile_and_proactive_evidence(self):
        from src.cli import main
        self.prepare_regression()
        self.fake.actions = [self.write_fix, PASS]
        self.assertEqual(main(["run", self.rid, "--profile", "neon"],
                              root=self.engine, factory=self.fake.factory), 0)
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
        self.assertEqual(s["tasks"]["T9"]["round"], 1)
        self.assertEqual(self.execute()["status"], "PAUSED")
        self.assertTrue(self.lock.exists())

    def test_evidence_retry_can_finish_without_handoff(self):
        self.prepare_regression(required=False)
        blocked = "EVIDENCE: REGRESSION\nVERDICT: BLOCKED\nSUMMARY: 需要对照"
        self.fake.actions = [self.write_fix, blocked, PASS]
        s = self.execute(profile="codex")
        self.assertEqual(s["status"], "DONE")
        events = s["tasks"]["T9"]["history"]
        tests = [e for e in events if e["step"] == "TEST"]
        self.assertEqual([e["result"] for e in tests], ["OK", "OK"])
        control = tests[-1]["tests"][0]["control"]
        self.assertEqual(control["candidate"], s["final"]["tree"])
        self.assertEqual(control["code"], 1)
        self.assertFalse(self.lock.exists())

    def test_wb3_inconclusive_baseline_cannot_pass(self):
        self.prepare_regression()
        def broken():
            self.put("tests/test_value.py", "from pathlib import Path\n"
                     "if Path('a.txt').read_text() != 'fixed': raise ImportError('broken')\n")
            self.put("a.txt", "fixed")
            return "log"
        self.fake.actions = [broken, PASS]
        s = self.execute()
        self.assertEqual(s["pause_reason"], "review_blocked")
        self.assertIsNone(s["tasks"]["T9"]["tested_tree"])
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
        (self.engine / "config.local.toml").write_text(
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
        s = Engine(self.engine, runner.factory).execute(self.rid, "run", profile="agy_review")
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
            s = Engine(self.engine, runner.factory).execute(self.rid, "run", from_step="review")
        self.assertEqual(s["status"], "PAUSED")
        self.assertEqual(s["pause_reason"], "review_mutated_workspace")
        self.assertIsNone(s["in_flight"])
        self.assertEqual(len(seen), 2)

        # 重审不改副本时可正常完成
        s = Engine(self.engine, runner.factory).execute(self.rid, "run", from_step="review")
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
            code = main(["run", self.rid], root=self.engine, factory=self.fake.factory)
        self.assertEqual(code, 0)
        out = buf.getvalue()
        self.assertIn("[1/1] T9 修改 a", out)
        self.assertRegex(out, r"r1 IMPLEMENT gui_manual \.\.\. OK \(\d+\.\ds\)")
        self.assertRegex(out, r"r1 TEST unit \.\.\. OK \(\d+\.\ds\)")
        self.assertRegex(out, r"r1 REVIEW gui_manual \.\.\. REJECT \(\d+\.\ds\)")
        self.assertRegex(out, r"r2 IMPLEMENT gui_manual \.\.\. OK \(\d+\.\ds\)")
        self.assertRegex(out, r"r2 REVIEW gui_manual \.\.\. PASS \(\d+\.\ds\)")
        self.assertIn("FINAL\n", out)
        self.assertRegex(out, r"TEST full \.\.\. OK \(\d+\.\ds\)")
        # 确认不附带 REVIEW SUMMARY 文本
        self.assertNotIn("需要改动", out)
        self.assertNotIn("已独立核对", out)

    def test_cli_run_closes_progress_line_on_pause(self):
        import contextlib
        import io
        from src.cli import main

        self.init(self.task)
        self.fake.actions = [self.change("bad", name="b.txt")]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = main(["run", self.rid], root=self.engine, factory=self.fake.factory)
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
        (self.engine / "config.local.toml").write_text(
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
        (self.engine / "config.local.toml").write_text(
            '[roles.review]\nrunner = "agy_cli"\nmodel = "gemini-4-neon-medium"\n'
            '[runners.agy_cli]\nprompt_max_bytes = 180000\n',
            encoding="utf-8",
        )
        s = self.execute()
        self.assertEqual(s["status"], "DONE")
        self.assertEqual([c[0] for c in self.calls], ["IMPLEMENT", "REVIEW"])

    def test_prompt_max_bytes_degrades_implement_then_blocks_if_still_over(self):
        # IMPLEMENT 超限时先降级为 diff --stat 重建并放行；若降级后仍超限则阻断
        (self.engine / "config.local.toml").write_text(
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
        (self.engine / "config.local.toml").write_text(
            '[roles.implement]\nrunner = "agy_cli"\nmodel = "gemini-4-neon-medium"\n'
            '[runners.agy_cli]\nprompt_max_bytes = 50\n',
            encoding="utf-8",
        )
        self.calls.clear()
        s2 = Engine(self.engine, self.fake.factory).init(self.draft, allow_dirty=True)
        self.rid = s2["run_id"]
        res = self.execute()
        self.assertEqual(res["status"], "PAUSED")
        self.assertEqual(res["pause_reason"], "diff_too_large")
        self.assertIn("实施提示词", res["pause_detail"])
        self.assertEqual(self.calls, [])
