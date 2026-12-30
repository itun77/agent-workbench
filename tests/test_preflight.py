import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import Mock, patch

from src.cli import main
from src.config import ENGINE_ROOT
from src.git_ops import Snapshots
from src.runners import RunResult

if __package__:
    from .test_engine import review_reply
    from .test_git_ops import GitFixture
else:
    from test_engine import review_reply
    from test_git_ops import GitFixture


class PreflightTests(GitFixture):
    def setUp(self):
        super().setUp()
        self.engine = self.base / "engine"
        (self.engine / "prompts").mkdir(parents=True)
        for name in ("config.toml", "prompts/preflight.md"):
            shutil.copyfile(ENGINE_ROOT / name, self.engine / name)
        self.home = self.base / "home"
        (self.home / "projects").mkdir(parents=True)
        (self.home / "projects/demo.toml").write_text(f"""
name = "demo"
workspace = "{self.root.as_posix()}"
max_revisions = 1
test_timeout_sec = 10
untracked_max_mb = 1
diff_max_bytes = 200000
generated_files = []
default_suite = "unit"
final_suites = ["full"]
[test_suites]
unit = ["python", "-m", "unittest"]
full = ["python", "all_tests.py"]
""", encoding="utf-8")
        self.local = self.home / "config.local.toml"
        self.privacy = """[preflight.privacy]
exact_names = ["demohold", "demohold.json", ".demohold"]
prefixes = ["demo-start-"]
suffixes = [".demoend"]
contains = ["demo-middle"]
allow_names = ["demo-start-ok"]
"""
        self.local.write_text(self.privacy, encoding="utf-8")
        self.draft = self.base / "tasks.json"
        self.plan = dict(schema_version="1", project="demo", title="整理示例", global_constraints=["不得删除记录"],
                         tasks=[dict(id="T1", title="去重", goal="按编号去重", allowed_files=["a.txt"],
                                     acceptance=["保留首次出现的记录"], test_args=["-v"])])
        self.draft.write_text(json.dumps(self.plan), encoding="utf-8")
        self.reports = self.home / "preflights"
        self.runner = Mock()
        self.factory = Mock(return_value=self.runner)
        self.reply = "检查了任务范围和验收条件。\n" + review_reply()
        self.runner.run.side_effect = self.respond

    def respond(self, prompt, workdir, output, model, timeout, step):
        self.assertEqual(step, "REVIEW")
        self.assertNotEqual(workdir.resolve(), self.root)
        self.assertFalse((self.home / "runs").exists())
        self.assertFalse((self.root / ".git/wb.lock").exists())
        self.assertFalse((workdir / ".git").exists())
        output.write_bytes(self.reply.encode())
        return RunResult("OK", 0, output, 0, actual_model="demo-model")

    def invoke(self, *options, profile="codex", real=False):
        argv = ["preflight", str(self.draft), *options]
        if profile:
            argv.extend(["--profile", profile])
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(argv, root=self.engine, home=self.home, factory=None if real else self.factory)
        return code, stdout.getvalue() + stderr.getvalue()

    def test_private_config_required_only_for_preflight(self):
        for value in ("", "[preflight.privacy]\n", '[preflight.privacy]\ncontains = "demo"\n',
                      '[preflight.privacy]\nunknown = ["demo"]\n', '[preflight.privacy]\ncontains = [""]\n'):
            with self.subTest(value=value):
                self.local.write_text(value, encoding="utf-8")
                code, text = self.invoke()
                self.assertEqual(code, 1, text)
                self.assertIn("隐私", text)
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(main(["validate", str(self.draft)], root=self.engine, home=self.home), 0)
        self.factory.assert_not_called()

    def test_policy_must_come_from_private_config(self):
        with (self.engine / "config.toml").open("a", encoding="utf-8") as stream:
            stream.write("\n" + self.privacy)
        self.local.write_text("", encoding="utf-8")
        self.assertEqual(self.invoke()[0], 1)
        self.factory.assert_not_called()

    def test_local_policy_applies_to_each_segment_and_is_not_disclosed(self):
        for name in ("DemoHold", "demo-start-item", "item.DeMoEnD", "sub-demo-middle-x"):
            with self.subTest(name=name):
                directory = self.base / name
                directory.mkdir()
                req = directory / "notes.md"
                req.write_bytes(b"fixture")
                code, text = self.invoke("--requirements", str(req))
                self.assertEqual(code, 1, text)
                self.assertIn("敏感", text)
                self.assertNotIn(name.casefold(), text.casefold())
        original = self.draft
        self.draft = self.base / "DemoHold" / "tasks.json"
        self.draft.write_bytes(original.read_bytes())
        self.assertEqual(self.invoke()[0], 1)
        self.draft = original
        self.put("demo-start-ok/x-demo-middle-y.md", "demo")
        self.assertEqual(self.invoke()[0], 1)
        self.factory.assert_not_called()
        self.local.write_text('[preflight.privacy]\ncontains = ["demo-unused-token"]\n', encoding="utf-8")
        code, text = self.invoke()
        self.assertEqual(code, 0, text)
        self.assertNotIn("demo-unused-token", self.runner.run.call_args.args[0])
        for p in self.reports.glob("review-*/*"):
            self.assertNotIn("demo-unused-token", p.read_text(encoding="utf-8"))

    def test_local_config_itself_is_never_a_review_input(self):
        code, text = self.invoke("--requirements", str(self.local))
        self.assertEqual(code, 1, text)
        self.assertNotIn("demo-middle", text)
        self.factory.assert_not_called()

    def test_changed_policy_invalidates_result(self):
        def change(*args):
            self.local.write_text(self.privacy.replace("demo-middle", "other"), encoding="utf-8")
            return self.respond(*args)

        self.runner.run.side_effect = change
        code, text = self.invoke()
        self.assertEqual(code, 1, text)
        self.assertIn("重新预审", text)
        self.assertFalse(list(self.reports.glob("*/receipt.json")))

    def test_input_parents_reject_actual_directory_links(self):
        target = self.base / "target"
        target.mkdir()
        (target / "tasks.json").write_bytes(self.draft.read_bytes())
        (target / "notes.md").write_bytes(b"fixture")
        link = self.base / "linked"
        if os.name == "nt":
            subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)],
                           check=True, stdout=subprocess.DEVNULL)
        else:
            link.symlink_to(target, target_is_directory=True)
        code, text = self.invoke("--requirements", str(link / "notes.md"))
        self.assertEqual(code, 1, text)
        self.assertIn("链接", text)
        self.draft = link / "tasks.json"
        code, text = self.invoke()
        self.assertEqual(code, 1, text)
        self.assertIn("链接", text)
        self.factory.assert_not_called()

    def test_temporary_objects_never_land_in_project(self):
        def inspect(prompt, workdir, *args):
            self.assertEqual((workdir / "demo[0].md").read_bytes(), b"synthetic worktree edit")
            return self.respond(prompt, workdir, *args)

        self.runner.run.side_effect = inspect
        self.put("demo[0].md", "synthetic worktree edit")
        before = self.git("count-objects", "-v")
        code, text = self.invoke()
        self.assertEqual(code, 0, text)
        self.assertEqual(self.git("count-objects", "-v"), before)
        self.assertFalse(list(self.reports.glob("tmp-*")))

    def test_directory_replacement_after_path_check_cannot_store_blob(self):
        original = Snapshots._check_sizes
        self.put("swap", "initial")
        before = self.git("count-objects", "-v")

        def change(snap):
            paths = original(snap)
            (self.root / "swap").rename(self.base / "previous")
            self.put("swap/demoHold/notes.md", "synthetic change")
            return paths

        with patch.object(Snapshots, "_check_sizes", change):
            code, text = self.invoke()
        self.assertEqual(self.git("count-objects", "-v"), before)
        self.assertEqual(code, 1, text)
        self.assertIn("敏感", text)
        self.factory.assert_not_called()

    def test_project_material_size_and_independence(self):
        self.plan["design_doc"] = "demo.local"
        self.draft.write_text(json.dumps(self.plan), encoding="utf-8")
        for body in (b" \n\t", b"\xef\xbb\xbf" + self.draft.read_bytes() + b"\r\n", b"a" * (1024**2 + 1)):
            with self.subTest(size=len(body)):
                (self.root / "demo.local").write_bytes(body)
                code, text = self.invoke()
                self.assertEqual(code, 1, text)
        self.put("demo.local", "valid")
        self.put("AGENTS.md", "x" * (1024**2 + 1))
        code, text = self.invoke()
        self.assertEqual(code, 1, text)
        self.assertIn("上限", text)
        self.factory.assert_not_called()
        self.put("AGENTS.md", "x" * 1024**2)
        self.assertEqual(self.invoke()[0], 0)

    def test_missing_or_empty_answer_keeps_actual_diagnostics(self):
        for empty in (False, True):
            script = "import sys; print('diagnostics',file=sys.stderr)"
            if empty:
                script += "; open(sys.argv[1],'wb').close()"
            cmd = json.dumps([sys.executable, "-c", script, "{final_file}", "{model_args}", "{step_args}"])
            self.local.write_text(self.privacy + '[roles.review]\nrunner="demo"\n[runners.demo]\n'
                                  f'type="subprocess"\ncmd={cmd}\nmodel_args=[]\noutput_mode="final_file"\n'
                                  '[runners.demo.step_args]\nimplement=[]\nreview=[]\n', encoding="utf-8")
            code, text = self.invoke(profile=None, real=True)
            self.assertEqual(code, 1, text)
            self.assertNotIn("answer.md", text)
            self.assertNotIn("tmp-", text)
            self.assertTrue(any(str(p.parent) in text for p in self.reports.glob("failed-*/answer.stderr.log")))
        self.assertEqual(len(list(self.reports.glob("failed-*"))), 2)
        self.assertFalse(list(self.reports.glob("*/receipt.json")))

    def test_single_line_failure_is_bounded(self):
        self.runner.run.side_effect = None
        self.runner.run.return_value = RunResult("FAILED", 1, self.draft, 0, "failed " + "x" * 5000 + "TAIL")
        code, text = self.invoke()
        self.assertEqual(code, 1, text)
        self.assertNotIn("TAIL", text)
        self.assertLess(len(text), 400)

    def test_read_only_review_of_current_snapshot_and_receipt(self):
        self.put("AGENTS.md", "遵守项目约定")
        design = self.put("design.md", "事件按编号唯一")
        self.plan["design_doc"] = "design.md"
        self.draft.write_text(json.dumps(self.plan), encoding="utf-8")
        requirements = self.base / "requirements.md"
        requirements.write_text("仅保留首条", encoding="utf-8")
        self.put("a.txt", "staged")
        self.git("add", "a.txt")
        self.put("a.txt", "unstaged")
        self.put("omit.local", "ignored")
        index = self.root / ".git/index"
        before = index.read_bytes(), self.draft.read_bytes(), self.git("show-ref")

        def inspect(prompt, workdir, *args):
            self.assertEqual((workdir / "a.txt").read_text(), "unstaged")
            self.assertFalse((workdir / "omit.local").exists())
            for item in ("遵守项目约定", "事件按编号唯一", "仅保留首条", "不得删除记录", "保留首次出现的记录",
                         "unittest", "-v", "all_tests.py", "a.txt", "<WB_RESULT>"):
                self.assertIn(item, prompt)
            return self.respond(prompt, workdir, *args)

        self.runner.run.side_effect = inspect
        code, text = self.invoke("--requirements", str(requirements))
        self.assertEqual(code, 0, text)
        self.assertIn("PASS", text)
        self.assertNotIn("<WB_RESULT>", text)
        self.assertEqual(self.factory.call_args.args[0], "codex_cli")
        self.assertEqual(before, (index.read_bytes(), self.draft.read_bytes(), self.git("show-ref")))
        self.assertFalse((self.home / "runs").exists())
        receipt, = self.reports.glob("*/receipt.json")
        info = json.loads(receipt.read_bytes())
        for key, path in (("tasks", self.draft), ("design", design), ("requirements", requirements),
                          ("report", receipt.with_name("report.md"))):
            self.assertEqual(info[key + "_sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(info["verdict"], "PASS")
        self.assertEqual(info["actual_model"], "demo-model")
        self.assertEqual(info["project"], "demo")
        self.assertTrue(info["tree"])
        self.assertTrue(info["tests_sha256"])

    def test_sensitive_paths_are_rejected_before_git_stores_new_objects(self):
        for idx, (tracked, name) in enumerate((
            (False, "sub/demo.DEMOEND"),
            (True, "sub/demo.DEMOEND"),
            (False, "demohold.json"),
            (False, "config/a-demo-middle.json"),
            (False, "demohold/notes.md"),
        )):
            with self.subTest(idx=idx, tracked=tracked, name=name):
                target = self.root / name
                if tracked:
                    self.put(name, "initial fixture")
                    self.git("add", name)
                self.put(name, f"synthetic marker {idx}")
                before = self.git("count-objects", "-v")
                try:
                    code, text = self.invoke()
                    self.assertEqual(code, 1, text)
                    self.assertIn("敏感", text)
                    self.assertEqual(self.git("count-objects", "-v"), before)
                finally:
                    if tracked:
                        self.git("rm", "-f", "--quiet", name)
                    elif target.exists():
                        target.unlink()
        self.factory.assert_not_called()

    def test_input_files_reject_sensitive_names_links_and_oversized_files(self):
        for name in ("demohold.json", "a-demo-middle.md", ".demohold"):
            with self.subTest(req=name):
                req = self.base / name
                req.write_text("requirement text", encoding="utf-8")
                code, text = self.invoke("--requirements", str(req))
                self.assertEqual(code, 1, text)
                self.assertIn("敏感", text)

        self.put("demohold/design.md", "design text")
        self.plan["design_doc"] = "demohold/design.md"
        self.draft.write_text(json.dumps(self.plan), encoding="utf-8")
        code, text = self.invoke()
        self.assertEqual(code, 1, text)
        self.assertIn("敏感", text)
        del self.plan["design_doc"]
        (self.root / "demohold/design.md").unlink()
        self.draft.write_text(json.dumps(self.plan), encoding="utf-8")

        valid_req = self.base / "req.md"
        valid_req.write_text("独立需求内容", encoding="utf-8")
        with patch("src.preflight.is_link", return_value=True):
            code, text = self.invoke("--requirements", str(valid_req))
            self.assertEqual(code, 1, text)
            self.assertIn("链接", text)

        huge_req = self.base / "huge_req.md"
        huge_req.write_bytes(b"a" * (1024 * 1024 + 1))
        code, text = self.invoke("--requirements", str(huge_req))
        self.assertEqual(code, 1, text)
        self.assertIn("上限", text)

        deep_draft = self.base / "deep.json"
        deep_draft.write_text("[" * 2500 + "]" * 2500, encoding="utf-8")
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            deep_code = main(["preflight", str(deep_draft), "--profile", "codex"],
                             root=self.engine, home=self.home, factory=self.factory)
        self.assertEqual(deep_code, 1)
        self.factory.assert_not_called()

    def test_existing_result_file_and_duplicate_requirements_fail_before_ai(self):
        self.put("out.json", "{}\n")
        self.git("add", "out.json")
        bad_plan = dict(
            self.plan,
            result_file="out.json",
            tasks=[dict(self.plan["tasks"][0], allowed_files=["a.txt", "out.json"])],
        )
        self.draft.write_text(json.dumps(bad_plan), encoding="utf-8")
        code, text = self.invoke()
        self.assertEqual(code, 1, text)
        self.assertIn("out.json", text)

        self.draft.write_text(json.dumps(self.plan), encoding="utf-8")
        code, text = self.invoke("--requirements", str(self.draft))
        self.assertEqual(code, 1, text)

        dup_req = self.base / "copied_tasks.md"
        dup_req.write_bytes(self.draft.read_bytes())
        code, text = self.invoke("--requirements", str(dup_req))
        self.assertEqual(code, 1, text)

        self.put("design.md", "独立设计正文")
        self.plan["design_doc"] = "design.md"
        self.draft.write_text(json.dumps(self.plan), encoding="utf-8")
        code, text = self.invoke("--requirements", str(self.root / "design.md"))
        self.assertEqual(code, 1, text)
        self.factory.assert_not_called()

    def test_incomplete_reject_withholds_receipt_and_failures_keep_diagnostics_safely(self):
        self.reply = "[P1] 仅检查前半部分\n" + review_reply("REJECT", "尚未审完", coverage="NONE")
        code, text = self.invoke()
        self.assertEqual(code, 2, text)
        self.assertIn("未完整覆盖", text)
        self.assertFalse(list(self.reports.glob("*/receipt.json")))
        self.assertEqual(len(list(self.reports.glob("*/report.md"))), 1)

        def write_malformed(prompt, workdir, output, model, timeout, step):
            output.write_text("详细的预审分析正文\n<WB_RESULT>\n{bad json}\n</WB_RESULT>\n", encoding="utf-8")
            return RunResult("OK", 0, output, 0, actual_model="demo-model")

        self.runner.run.side_effect = write_malformed
        code, text = self.invoke()
        self.assertEqual(code, 1, text)
        self.assertFalse(list(self.reports.glob("*/receipt.json")))
        saved_raw = list(self.reports.glob("failed-*/answer.md"))
        self.assertEqual(len(saved_raw), 1)
        self.assertIn("详细的预审分析正文", saved_raw[0].read_text(encoding="utf-8"))

        def fail_with_leak(prompt, workdir, output, model, timeout, step):
            output.with_suffix(".stderr.log").write_text("INTERNAL_PROMPT_FRAGMENT", encoding="utf-8")
            return RunResult("FAILED", 2, output, 0, "exit=2\nINTERNAL_PROMPT_FRAGMENT")

        self.runner.run.side_effect = fail_with_leak
        code, text = self.invoke()
        self.assertEqual(code, 1, text)
        self.assertIn("exit=2", text)
        self.assertNotIn("INTERNAL_PROMPT_FRAGMENT", text)
        self.assertTrue(list(self.reports.glob("failed-*/*.stderr.log")))

    def test_ignored_files_and_example_do_not_block_preflight(self):
        self.put("demo-start-ok", "example")
        self.put("demo-start-ignored.local", "ignored fixture")
        code, text = self.invoke()
        self.assertEqual(code, 0, text)

    def test_materials_changed_before_snapshot_are_not_sent(self):
        self.plan["design_doc"] = "design.md"
        self.draft.write_text(json.dumps(self.plan), encoding="utf-8")
        self.put("design.md", "version A")
        snapshot = Snapshots.snapshot

        def change(snapshots):
            self.put("design.md", "version B")
            return snapshot(snapshots)

        with patch.object(Snapshots, "snapshot", change):
            code, text = self.invoke()
        self.assertEqual(code, 1, text)
        self.assertIn("重新预审", text)
        self.factory.assert_not_called()
        self.assertFalse(list(self.reports.glob("*/receipt.json")))

    def test_snapshot_must_match_prompt_even_if_source_was_restored(self):
        rules = self.put("AGENTS.md", "version A")
        request = self.put("requirements.md", "version A")
        self.draft = self.put("tasks.json", json.dumps(self.plan))
        snapshot = Snapshots.snapshot
        for path in (rules, request, self.draft):
            with self.subTest(name=path.name):
                original = path.read_bytes()

                def change(snapshots):
                    path.write_bytes(b"version B")
                    tree = snapshot(snapshots)
                    path.write_bytes(original)
                    return tree

                with patch.object(Snapshots, "snapshot", change):
                    code, text = self.invoke("--requirements", str(request))
                self.assertEqual(code, 1, text)
                self.assertIn("重新预审", text)
                self.factory.assert_not_called()

    def test_index_change_during_review_invalidates_result(self):
        self.put("a.txt", "changed")

        def stage(*args):
            self.git("add", "a.txt")
            return self.respond(*args)

        self.runner.run.side_effect = stage
        code, text = self.invoke()
        self.assertEqual(code, 1, text)
        self.assertIn("重新预审", text)
        self.assertFalse(list(self.reports.glob("*/receipt.json")))

    def test_stale_inputs_invalidate_review_before_receipt(self):
        self.plan["design_doc"] = "design.local"
        self.draft.write_text(json.dumps(self.plan), encoding="utf-8")
        request = self.base / "requirements.md"
        request.write_bytes(b"required")
        design = self.put("design.local", "ignored design")
        rules = self.put("AGENTS.md", "rules")
        project = self.home / "projects/demo.toml"
        for path in (self.draft, request, design, rules, self.root / "a.txt", project):
            with self.subTest(name=path.name):
                original = path.read_bytes()

                def change(*args):
                    path.write_bytes(original.replace(b"all_tests.py", b"new_tests.py") if path == project
                                     else original + b" ")
                    return self.respond(*args)

                self.runner.run.side_effect = change
                try:
                    code, text = self.invoke("--requirements", str(request))
                finally:
                    path.write_bytes(original)
                self.assertEqual(code, 1, text)
                self.assertIn("重新预审", text)
                self.assertFalse(list(self.reports.glob("*/receipt.json")))

    def test_missing_requirements_and_review_findings(self):
        self.local.write_text(self.privacy + '[roles.review]\nrunner = "agy_cli"\n', encoding="utf-8")
        self.reply = "[P1] T1 缺少冲突处理规则\n" + review_reply("REJECT", "补充设计")
        code, text = self.invoke(profile=None)
        self.assertEqual(code, 2, text)
        self.assertEqual(self.factory.call_args.args[0], "agy_cli")
        for value in ("REJECT", "未核实", "T1 缺少冲突处理规则", "补充设计"):
            self.assertIn(value, text)
        self.assertIn("未核实", self.runner.run.call_args.args[0])
        path, = self.reports.glob("*/report.md")
        self.assertIn("未核实", path.read_text(encoding="utf-8"))
        self.assertEqual(json.loads(path.with_name("receipt.json").read_bytes())["verdict"], "REJECT")

    def test_invalid_plan_manual_role_and_budget_fail_before_execution(self):
        self.assertIn("--profile", self.invoke(profile=None)[1])
        self.local.write_text(self.privacy + '[runners.codex_cli]\nprompt_max_bytes = 10\n', encoding="utf-8")
        self.assertIn("上限", self.invoke()[1])
        self.draft.write_text("{}", encoding="utf-8")
        self.assertIn("非法标识符", self.invoke()[1])
        self.factory.assert_not_called()
        self.assertFalse(list(self.reports.glob("*/receipt.json")))

    def test_bad_or_inapplicable_results_do_not_issue_receipts(self):
        for result in ("", "invalid", self.reply + "\n" + self.reply, review_reply(coverage="NONE"),
                       review_reply("REJECT", escalate="DESIGN_RISK"),
                       review_reply("BLOCKED", coverage="NONE", evidence="REGRESSION")):
            with self.subTest(result=result):
                self.reply = result
                self.assertEqual(self.invoke()[0], 1)
                self.assertFalse(list(self.reports.glob("*/receipt.json")))
        self.assertEqual(self.runner.run.call_count, 6)

    def test_blocked_and_runner_failure_do_not_issue_receipts(self):
        self.reply = review_reply("BLOCKED", "关键设计缺失", coverage="NONE")
        code, text = self.invoke()
        self.assertEqual(code, 2, text)
        self.assertIn("关键设计缺失", text)
        self.runner.run.side_effect = None
        self.runner.run.return_value = RunResult("FAILED", 1, self.draft, 0, "timeout")
        code, text = self.invoke()
        self.assertEqual(code, 1)
        self.assertIn("timeout", text)
        self.assertFalse(list(self.reports.glob("*/receipt.json")))

    def test_subprocess_cannot_change_source_via_review_copy(self):
        script = self.base / "review.py"
        script.write_text("from pathlib import Path\nPath('a.txt').write_text('changed')\n"
                          f"print({review_reply(summary='ok')!r})", encoding="utf-8")
        cmd = json.dumps([sys.executable, str(script), "{model_args}", "{step_args}"])
        self.local.write_text(self.privacy + f'[roles.review]\nrunner="demo"\n[runners.demo]\ntype="subprocess"\n'
                              f'cmd={cmd}\nmodel_args=[]\noutput_mode="stdout"\n'
                              '[runners.demo.step_args]\nimplement=[]\nreview=[]\n', encoding="utf-8")
        code, text = self.invoke(profile=None, real=True)
        self.assertEqual(code, 1, text)
        self.assertIn("副本", text)
        self.assertEqual((self.root / "a.txt").read_text(), "base\n")
        self.assertFalse(list(self.reports.glob("*/receipt.json")))
