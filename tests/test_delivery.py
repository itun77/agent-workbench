import json
import shutil
import subprocess
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from src import report
from src.engine import Engine
from src.lock import history_lock
from src.runners import make_runner

if __package__:
    from . import test_engine
else:
    import test_engine


class DeliveryTests(unittest.TestCase):
    def test_manual_packet_missing_receipt_then_recover_and_archive(self):
        fixture = test_engine.Flow()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.init()

        def resume():
            return Engine(fixture.engine, make_runner, home=fixture.home).execute(fixture.rid)

        s = resume()
        self.assertEqual(s["status"], "WAITING_MANUAL")
        packet = Path(s["manual_pending"]["packet"])
        self.assertIn("HEADER implement", packet.read_text(encoding="utf8"))
        self.assertIn(fixture.rid, packet.read_text(encoding="utf8"))
        fixture.put("a.txt", "done")
        s = resume()
        path = fixture.folder / s["manual_pending"]["output"]
        packet = Path(s["manual_pending"]["packet"])
        self.assertIn(str(path), packet.read_text(encoding="utf8"))
        self.assertEqual(resume()["status"], "WAITING_MANUAL")
        path.write_text(test_engine.PASS, encoding="utf8")
        self.assertEqual(resume()["status"], "DONE")
        shutil.rmtree(fixture.folder)
        stats = report.statistics(fixture.home, "demo")[0]
        self.assertEqual(stats["runs"], 1)
        self.assertEqual(stats["implementation"][0]["first_pass_rate"], 1)
        self.assertEqual(stats["reviews"][0]["decisions"], 1)

    def test_stats_multiple_models_and_override(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "home"
            def attempt(seq, step, model, **info):
                return dict(seq=seq, step=step, runner="sample", requested_model=model,
                            prompt_sha="abc", **info)
            events = [
                attempt(1, "IMPLEMENT", "A", result="OK", round=1),
                attempt(2, "TEST", "", failure_class="test_failed", round=1),
                attempt(3, "IMPLEMENT", "B", result="OK", round=2),
                attempt(4, "TEST", "", result="OK", round=2),
                attempt(5, "REVIEW", "C", verdict="REJECT", round=2),
                attempt(5, "APPROVE", "", related_review_seq=5, override_reason="verified")]
            row = dict(run_id="20260101-001", project="demo", status="DONE",
                       tasks={"T1": dict(status="DONE", round=2, skipped=False, history=events)})
            report.append_once(root, row)
            report.append_once(root, row)
            report.append_once(root, dict(row, project="other", run_id="20260101-002"))
            data = report.statistics(root, "demo")[0]
            self.assertEqual(data["runs"], 1)
            self.assertEqual(data["average_rounds"], 2)
            models = {x["model"]: x for x in data["implementation"]}
            self.assertEqual(models["A"]["first_pass_rate"], 0)
            self.assertEqual(models["A"]["failed_rounds"], 1)
            self.assertIsNone(models["B"]["first_pass_rate"])
            self.assertEqual(data["reviews"][0]["overturned"], 1)
            self.assertEqual(data["reviews"][0]["reject_rate"], 1)
            self.assertEqual(len(report.statistics(root)), 2)

    def test_cli_to_cli_two_independent_processes(self):
        fixture = test_engine.Flow()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        program = fixture.engine / "fake client.py"
        program.write_text("""
from pathlib import Path
import sys
mode = sys.argv[1]
text = sys.stdin.buffer.read().decode()
if mode == 'IMPLEMENT':
    assert 'HEADER implement' in text
    Path('a.txt').write_text('done')
    print('PRIVATE IMPLEMENTATION NOTES')
else:
    assert 'HEADER review' in text and 'PRIVATE IMPLEMENTATION NOTES' not in text
    assert '+done' in text
    print('VERDICT: PASS')
    print('SUMMARY: correct')
""", encoding="utf-8")
        conf = fixture.engine / "config.toml"
        code = conf.read_text(encoding="utf-8").replace('runner = "gui_manual"', 'runner = "local"')
        cmd = json.dumps([sys.executable, str(program), "{model_args}", "{step_args}"], ensure_ascii=False)
        conf.write_text(code + '\n[runners.local]\ntype="subprocess"\noutput_mode="stdout"\n'
                        'model_args=[]\ncmd=' + cmd + '\n[runners.local.step_args]\n'
                        'implement=["IMPLEMENT"]\nreview=["REVIEW"]\n', encoding="utf-8")
        fixture.init()
        s = Engine(fixture.engine, make_runner, home=fixture.home).execute(fixture.rid)
        self.assertEqual(s["status"], "DONE")
        self.assertEqual(s["final"]["tree"], s["tasks"]["T1"]["done_tree"])
        self.assertEqual((fixture.root / "a.txt").read_text(), "done")
        self.assertFalse(fixture.lock.exists())


    def test_two_projects_finish_while_history_is_busy(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "home"
            script = """
import sys
from pathlib import Path
from src.lock import allocate_run
from src.report import append_once
root = Path(sys.argv[1])
print("ready", flush=True)
rid = allocate_run(root).name
append_once(root, dict(project=sys.argv[2], run_id=rid, tasks={}, status="DONE"))
"""
            projects = ["demo", "other"]
            with history_lock(root):
                writers = [subprocess.Popen([sys.executable, "-B", "-c", script, str(root), name],
                           cwd=Path(__file__).resolve().parents[1], stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE) for name in projects]
                for proc in writers:
                    self.assertEqual(proc.stdout.readline().strip(), b"ready")
                # 模拟另一次终态刷盘的短暂占用。
                time.sleep(0.15)
            results = [(p.communicate(timeout=10)[1], p.returncode) for p in writers]
            for err, code in results:
                self.assertEqual(code, 0, err)
            rows = (root / "data/history.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len({json.loads(row)["run_id"] for row in rows}), 2)
            for name in projects:
                self.assertEqual(report.statistics(root, name)[0]["runs"], 1)


    def test_two_registered_projects_keep_separate_workspaces_suites_and_roles(self):
        a, b = test_engine.Flow(), test_engine.Flow()
        for name, fixture in [("demo", a), ("second", b)]:
            fixture.setUp()
            self.addCleanup(fixture.doCleanups)
            check = f"from pathlib import Path; assert Path('a.txt').read_text() == '{name}'"
            fixture.configure(test=check, final=check)
            fixture.fake.actions = [fixture.change(name), test_engine.PASS]
        a.init()
        other = a.home / "projects/second.toml"
        other.write_text(b.config.read_text(encoding="utf-8").replace('name = "demo"', 'name = "second"'),
                         encoding="utf-8")
        draft = json.loads(a.draft.read_bytes())
        b.draft.write_text(json.dumps(dict(draft, project="second")), encoding="utf-8")
        second = Engine(a.engine, b.fake.factory, home=a.home)
        rid = second.init(b.draft)["run_id"]
        self.assertNotEqual(rid, a.rid)
        self.assertEqual(a.execute(model="custom")["status"], "DONE")
        self.assertEqual(second.execute(rid)["status"], "DONE")
        self.assertEqual(a.calls[0][2], "custom")
        self.assertEqual(b.calls[0][2], "")
        self.assertEqual({row["project"] for row in report.statistics(a.home)}, {"demo", "second"})


    def test_final_repair_after_rollback_and_pre_suite_drift(self):
        fixture = test_engine.Flow()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.configure(final="assert open('a.txt').read() == 'fixed'")
        fixture.init()
        fixture.fake.actions = [fixture.change("first"), test_engine.PASS]
        self.assertEqual(fixture.execute()["pause_reason"], "final_regression_failed")
        self.assertEqual(fixture.execute("rollback")["pause_reason"], "rolled_back")
        fixture.put("a.txt", "new")
        self.assertEqual(fixture.execute()["pause_reason"], "final_regression_failed")
        fixture.put("a.txt", "fixed")
        fixture.fake.actions = [test_engine.PASS]
        state = fixture.execute()
        self.assertEqual(state["status"], "DONE")
        self.assertEqual(state["repair_specs"]["R1"]["final_logs"], [])
        self.assertEqual(state["tasks"]["R1"]["done_tree"], state["final"]["tree"])
