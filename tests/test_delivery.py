import io
import json
import os
import shutil
import subprocess
import sys
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory

from src import cli, report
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
        program.write_text(f"""
from pathlib import Path
import sys
mode = sys.argv[1]
text = sys.stdin.buffer.read().decode()
if mode == 'IMPLEMENT':
    assert 'HEADER implement' in text
    Path('a.txt').write_text('done')
    print('PRIVATE IMPLEMENTATION NOTES')
    print({test_engine.impl_reply(summary="done")!r})
else:
    assert 'HEADER review' in text and 'PRIVATE IMPLEMENTATION NOTES' not in text
    assert '+done' in text
    print({test_engine.review_reply(summary="correct")!r})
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

    @staticmethod
    def _cli_json(argv, *, root: Path, home: Path, factory=None):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(argv, root=root, home=home, factory=factory)
        raw = out.getvalue()
        lines = raw.splitlines()
        assert len(lines) == 1 and raw.endswith("\n"), f"预期单行 JSON 输出，实际: {raw!r}, stderr={err.getvalue()!r}"
        return code, json.loads(lines[0]), err.getvalue()

    def test_result_delivery_success_immutability_and_legacy_state(self):
        fixture = test_engine.Flow()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)

        # 1) 声明 result_file，成功交付含中文 JSON 对象，且不写入 status / history / summary
        task = dict(fixture.task, allowed_files=["a.txt", "artifacts/result.json"])
        draft = {
            "schema_version": "1",
            "project": "demo",
            "title": "结果交付示例",
            "global_constraints": ["仅使用合成占位数据"],
            "result_file": "artifacts/result.json",
            "tasks": [task],
        }
        fixture.draft.write_text(json.dumps(draft, ensure_ascii=False), encoding="utf-8")
        sentinel = "SENTINEL_DELIVERY_PAYLOAD_ONLY"
        expected_obj = {"状态": "完成", "指标": {"count": 3, "ratio": 0.5}, "marker": sentinel}

        def impl_ok():
            fixture.put("a.txt", "done\n")
            fixture.put("artifacts/result.json", json.dumps(expected_obj, ensure_ascii=False))
            return "ok"

        code, init_env, _ = self._cli_json(
            ["init", "--tasks", str(fixture.draft), "--request-id", "Req-Delivery-01", "--json"],
            root=fixture.engine, home=fixture.home,
        )
        self.assertEqual(code, 0, init_env)
        rid = init_env["data"]["run_id"]
        self.assertFalse(init_env["data"]["reused"])

        # 未完成时 wb result 必须退出 1 且报 result_not_ready，无部分结果
        code, not_ready, _ = self._cli_json(["result", rid], root=fixture.engine, home=fixture.home)
        self.assertEqual(code, 1)
        self.assertFalse(not_ready["ok"])
        self.assertIsNone(not_ready["data"])
        self.assertEqual(not_ready["error"]["code"], "result_not_ready")

        fixture.fake.actions = [impl_ok, test_engine.PASS]
        code, run_env, _ = self._cli_json(
            ["run", rid, "--json"], root=fixture.engine, home=fixture.home, factory=fixture.fake.factory,
        )
        self.assertEqual(code, 0, run_env)
        self.assertEqual(run_env["data"]["status"], "DONE")
        self.assertNotIn(sentinel, json.dumps(run_env, ensure_ascii=False))

        # 常规 status / history.jsonl / summary.md 均不泄露结果负载
        code, status_env, _ = self._cli_json(["status", rid, "--json"], root=fixture.engine, home=fixture.home)
        self.assertEqual(code, 0)
        self.assertNotIn(sentinel, json.dumps(status_env, ensure_ascii=False))
        self.assertNotIn(sentinel, (fixture.home / "data/history.jsonl").read_text(encoding="utf-8"))
        self.assertNotIn(sentinel, (fixture.home / "runs" / rid / "summary.md").read_text(encoding="utf-8"))

        # 终态查询 wb result 返回冻结对象
        code, res_env, _ = self._cli_json(["result", rid, "--json"], root=fixture.engine, home=fixture.home)
        self.assertEqual(code, 0, res_env)
        self.assertTrue(res_env["ok"])
        self.assertEqual(res_env["command"], "result")
        self.assertEqual(res_env["data"]["run_id"], rid)
        self.assertEqual(res_env["data"]["project"], "demo")
        self.assertEqual(res_env["data"]["status"], "DONE")
        self.assertEqual(res_env["data"]["result"], expected_obj)
        final_tree = res_env["data"]["final_tree"]
        self.assertRegex(final_tree, r"^[a-f0-9]{40}$")

        # 2) 结果不可变：修改/删除原结果文件、删除 Git refs/wb 与运行日志后，wb result 返回仍完全一致
        fixture.put("artifacts/result.json", '{"tampered": true}\n')
        (fixture.root / "artifacts/result.json").unlink()
        refs = subprocess.check_output(
            ["git", "-C", str(fixture.root), "for-each-ref", "--format=%(refname)", "refs/wb/"]
        ).decode().splitlines()
        for ref in refs:
            subprocess.run(["git", "-C", str(fixture.root), "update-ref", "-d", ref], check=True)
        shutil.rmtree(fixture.home / "runs" / rid / "final")
        shutil.rmtree(fixture.home / "runs" / rid / "T1")
        code, res_after, _ = self._cli_json(["result", rid], root=fixture.engine, home=fixture.home)
        self.assertEqual(code, 0, res_after)
        self.assertEqual(res_after["data"], res_env["data"])

        # 3) 已声明而 DONE 负载缺失或损坏必须报 invalid_state
        state_path = fixture.home / "runs" / rid / "state.json"
        saved = json.loads(state_path.read_text(encoding="utf-8"))
        for mutator_name, mutator in (
            ("missing_delivery", lambda s: s.pop("delivery", None)),
            ("wrong_tree", lambda s: s["delivery"].__setitem__("final_tree", "0" * 40)),
            ("non_dict_payload", lambda s: s["delivery"].__setitem__("payload", [1, 2])),
            ("mismatched_declared", lambda s: s.__setitem__("result_file", None)),
        ):
            with self.subTest(case=mutator_name):
                broken = json.loads(json.dumps(saved))
                mutator(broken)
                state_path.write_text(json.dumps(broken, ensure_ascii=False), encoding="utf-8")
                code, err_env, _ = self._cli_json(["result", rid], root=fixture.engine, home=fixture.home)
                self.assertEqual(code, 1)
                self.assertEqual(err_env["error"]["code"], "invalid_state")
        state_path.write_text(json.dumps(saved, ensure_ascii=False), encoding="utf-8")

        # 4) 兼容旧状态（无 result_file 键和 delivery 键的 DONE 运行）返回 result=null
        legacy_rid = "20260101-001"
        legacy_dir = fixture.home / "runs" / legacy_rid
        legacy_dir.mkdir(parents=True)
        legacy_tasks = json.dumps({
            "schema_version": "1",
            "project": "demo",
            "title": "旧版运行",
            "global_constraints": [],
            "tasks": [fixture.task],
        }, ensure_ascii=False).encode("utf-8")
        (legacy_dir / "tasks.json").write_bytes(legacy_tasks)
        legacy_state = json.loads(json.dumps(saved))
        legacy_state["run_id"] = legacy_rid
        legacy_state["tasks_sha256"] = report.hashlib.sha256(legacy_tasks).hexdigest() if hasattr(report, "hashlib") else __import__("hashlib").sha256(legacy_tasks).hexdigest()
        legacy_state.pop("result_file", None)
        legacy_state.pop("delivery", None)
        (legacy_dir / "state.json").write_text(json.dumps(legacy_state, ensure_ascii=False), encoding="utf-8")
        code, legacy_env, _ = self._cli_json(["result", legacy_rid], root=fixture.engine, home=fixture.home)
        self.assertEqual(code, 0, legacy_env)
        self.assertIsNone(legacy_env["data"]["result"])

    def test_result_rejects_non_regular_or_oversized_blobs(self):
        from src.git_ops import Repository, Snapshots

        # 验证 Git tree 层面对非普通 blob（符号链接 120000、目录 040000、子模块 160000）和超 1 MiB 的严格拒绝
        fixture = test_engine.GitFixture()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        repo = Repository(fixture.root)
        snaps = Snapshots(repo, fixture.run, 5)
        head = repo.git("rev-parse", "HEAD").decode().strip()

        def make_special_tree(mode: str, oid: str, path: str) -> str:
            idx = fixture.run / "special.index"
            idx.unlink(missing_ok=True)
            repo.git("read-tree", "HEAD", index=idx)
            repo.git("update-index", "--add", "--cacheinfo", f"{mode},{oid},{path}", index=idx)
            return repo.git("write-tree", index=idx).decode().strip()

        target_oid = repo.git("hash-object", "-w", "--stdin", data=b"a.txt").decode().strip()
        sym_tree = make_special_tree("120000", target_oid, "out/result.json")
        with self.assertRaisesRegex(ValueError, "普通文件"):
            snaps.read_blob(sym_tree, "out/result.json", max_bytes=report.RESULT_MAX_BYTES)

        gitlink_tree = make_special_tree("160000", head, "out/result.json")
        with self.assertRaisesRegex(ValueError, "普通文件"):
            snaps.read_blob(gitlink_tree, "out/result.json", max_bytes=report.RESULT_MAX_BYTES)

        nested_oid = repo.git("hash-object", "-w", "--stdin", data=b"{}").decode().strip()
        dir_tree = make_special_tree("100644", nested_oid, "out/result.json/sub.json")
        with self.assertRaisesRegex(ValueError, "普通文件"):
            snaps.read_blob(dir_tree, "out/result.json", max_bytes=report.RESULT_MAX_BYTES)

        oversize_raw = b'{"x":"' + b"a" * (report.RESULT_MAX_BYTES + 16) + b'"}'
        big_oid = repo.git("hash-object", "-w", "--stdin", data=oversize_raw).decode().strip()
        big_tree = make_special_tree("100644", big_oid, "out/result.json")
        with self.assertRaisesRegex(ValueError, "大小上限"):
            snaps.read_blob(big_tree, "out/result.json", max_bytes=report.RESULT_MAX_BYTES)

    def test_result_rejects_invalid_json(self):
        # 验证各种非严格 JSON 字节均被 parse_strict_json_object 拒绝
        deep = '{"a":' * 70 + '1' + '}' * 70
        bad_payloads = [
            ("utf8_bom", b'\xef\xbb\xbf{"ok": true}'),
            ("duplicate_keys", b'{"a": 1, "a": 2}'),
            ("nan", b'{"v": NaN}'),
            ("infinity", b'{"v": Infinity}'),
            ("neg_infinity", b'{"v": -Infinity}'),
            ("lone_surrogate", b'{"s": "\\uD800"}'),
            ("too_deep", deep.encode("utf-8")),
            ("array_root", b'[1, 2, 3]'),
            ("string_root", b'"hello"'),
            ("invalid_utf8", b'\xff\xfe'),
        ]
        for label, raw in bad_payloads:
            with self.subTest(bad_json=label), self.assertRaises(ValueError):
                report.parse_strict_json_object(raw)

    def test_result_delivery_invalid_blobs_pause_and_repair_flow(self):
        # 缺失 / 无效 JSON / 超 1 MiB 走 FINAL 失败暂停（无交付），经修复任务后成功交付
        for case_name, writer in (
            ("missing_file", lambda f: f.put("a.txt", "only-code\n")),
            ("duplicate_key", lambda f: (f.put("a.txt", "v1\n"), f.put("out/result.json", '{"k": 1, "k": 2}'))),
            ("oversized", lambda f: (f.put("a.txt", "v1\n"), f.put("out/result.json", '{"s":"' + "z" * (report.RESULT_MAX_BYTES + 32) + '"}'))),
        ):
            with self.subTest(case=case_name):
                flow = test_engine.Flow()
                flow.setUp()
                self.addCleanup(flow.doCleanups)
                if case_name == "oversized":
                    # 提高未跟踪单文件快照上限，确保测试由 FINAL 结果大小上限 1 MiB 触发而非快照门禁。
                    flow.config.write_text(
                        flow.config.read_text(encoding="utf-8").replace("untracked_max_mb = 1", "untracked_max_mb = 5"),
                        encoding="utf-8",
                    )
                task = dict(flow.task, allowed_files=["a.txt", "out/result.json"])
                flow.draft.write_text(json.dumps({
                    "schema_version": "1",
                    "project": "demo",
                    "title": f"失败修复-{case_name}",
                    "global_constraints": [],
                    "result_file": "out/result.json",
                    "tasks": [task],
                }, ensure_ascii=False), encoding="utf-8")
                code, init_env, _ = self._cli_json(
                    ["init", "--tasks", str(flow.draft), "--request-id", f"Req-Bad-{case_name}", "--json"],
                    root=flow.engine, home=flow.home,
                )
                self.assertEqual(code, 0, init_env)
                rid = init_env["data"]["run_id"]

                flow.fake.actions = [
                    lambda f=flow, w=writer: (w(f), "ok")[1],
                    test_engine.PASS,
                ]
                code, paused_env, _ = self._cli_json(
                    ["run", rid, "--json"], root=flow.engine, home=flow.home, factory=flow.fake.factory,
                )
                self.assertEqual(code, 2, paused_env)
                self.assertEqual(paused_env["data"]["status"], "PAUSED")
                self.assertEqual(paused_env["data"]["pause_reason"], "final_regression_failed")

                # FINAL 失败暂停时：request-id 仍可安全复用，且 wb result 必须报 result_not_ready
                code, retry_env, _ = self._cli_json(
                    ["init", "--tasks", str(flow.draft), "--request-id", f"Req-Bad-{case_name}", "--json"],
                    root=flow.engine, home=flow.home,
                )
                self.assertEqual(code, 0, retry_env)
                self.assertTrue(retry_env["data"]["reused"])
                self.assertEqual(retry_env["data"]["run_id"], rid)

                code, res_paused, _ = self._cli_json(["result", rid], root=flow.engine, home=flow.home)
                self.assertEqual(code, 1)
                self.assertEqual(res_paused["error"]["code"], "result_not_ready")

                # 通过 --from implement 追加修复任务，写出合法 JSON 后进入 DONE 并成功交付
                def repair_impl(f=flow, name=case_name):
                    f.put("out/result.json", json.dumps({"repaired": name, "ok": True}, ensure_ascii=False))
                    return "repaired"

                flow.fake.actions = [repair_impl, test_engine.PASS]
                code, done_env, _ = self._cli_json(
                    ["run", rid, "--from", "implement", "--json"],
                    root=flow.engine, home=flow.home, factory=flow.fake.factory,
                )
                self.assertEqual(code, 0, done_env)
                self.assertEqual(done_env["data"]["status"], "DONE")
                code, res_done, _ = self._cli_json(["result", rid], root=flow.engine, home=flow.home)
                self.assertEqual(code, 0, res_done)
                self.assertEqual(res_done["data"]["result"], {"repaired": case_name, "ok": True})

    def test_aborted_result_is_not_ready(self):
        aborted_flow = test_engine.Flow()
        aborted_flow.setUp()
        self.addCleanup(aborted_flow.doCleanups)
        aborted_flow.init()
        aborted_flow.execute("abort", reason="测试未完成结果不可读取")
        code, aborted_res, _ = self._cli_json(["result", aborted_flow.rid], root=aborted_flow.engine, home=aborted_flow.home)
        self.assertEqual(code, 1)
        self.assertEqual(aborted_res["error"]["code"], "result_not_ready")

    def test_cross_process_cli_delivery_and_concurrent_request_id(self):
        # T4 端到端跨进程验证：真实子进程共享隔离 home 串联 validate/init/重复 init/run/status/result，
        # 并使用文件屏障验证同键并发 init，不依赖脆弱的固定 sleep 假设。
        repo_root = Path(__file__).resolve().parents[1]
        fixture = test_engine.Flow()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)

        counter_file = fixture.base / "runner_count.txt"
        result_sentinel = "CROSS_PROCESS_RESULT_ONLY_MARKER"
        runner_script = fixture.base / "fake_runner.py"
        runner_script.write_text(f"""
import json, sys
from pathlib import Path

mode = sys.argv[1]
_ = sys.stdin.buffer.read()
counter = Path({str(counter_file)!r})
if mode == "IMPLEMENT":
    prev = int(counter.read_text(encoding="utf-8")) if counter.exists() else 0
    counter.write_text(str(prev + 1), encoding="utf-8")
    Path("a.txt").write_text("cross-process-done\\n", encoding="utf-8")
    out = Path("out/result.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({{"ok": True, "stage": "final", "marker": {result_sentinel!r}}}, ensure_ascii=False), encoding="utf-8")
    print("PRIVATE_RUNNER_STDOUT")
    print({test_engine.impl_reply(summary="done")!r})
else:
    print({test_engine.review_reply(summary="cross process verified")!r})
""", encoding="utf-8")

        conf = fixture.engine / "config.toml"
        base_cfg = conf.read_text(encoding="utf-8").replace('runner = "gui_manual"', 'runner = "local"')
        cmd = json.dumps([sys.executable, str(runner_script), "{model_args}", "{step_args}"], ensure_ascii=False)
        conf.write_text(
            base_cfg
            + '\n[runners.local]\ntype="subprocess"\noutput_mode="stdout"\nmodel_args=[]\ncmd='
            + cmd
            + '\n[runners.local.step_args]\nimplement=["IMPLEMENT"]\nreview=["REVIEW"]\n',
            encoding="utf-8",
        )

        task = dict(fixture.task, allowed_files=["a.txt", "out/result.json"])
        draft_path = fixture.draft
        draft_path.write_text(json.dumps({
            "schema_version": "1",
            "project": "demo",
            "title": "跨进程交付流水线",
            "global_constraints": ["仅使用合成占位数据"],
            "result_file": "out/result.json",
            "tasks": [task],
        }, ensure_ascii=False), encoding="utf-8")

        invoke_snippet = """
import json, sys
from pathlib import Path
from src.cli import main
root = Path(sys.argv[1])
home = Path(sys.argv[2])
argv = json.loads(sys.argv[3])
raise SystemExit(main(argv, root=root, home=home))
"""

        def run_cli_proc(argv):
            proc = subprocess.run(
                [sys.executable, "-B", "-c", invoke_snippet,
                 str(fixture.engine), str(fixture.home), json.dumps(argv, ensure_ascii=False)],
                cwd=repo_root, capture_output=True, text=True, encoding="utf-8", timeout=60,
            )
            lines = proc.stdout.splitlines()
            self.assertEqual(len(lines), 1, f"stdout={proc.stdout!r}, stderr={proc.stderr!r}")
            self.assertTrue(proc.stdout.endswith("\n"))
            self.assertEqual(proc.stderr, "")
            return proc.returncode, json.loads(lines[0])

        # 1) validate --json
        code, val_env = run_cli_proc(["validate", str(draft_path), "--json"])
        self.assertEqual(code, 0, val_env)
        self.assertTrue(val_env["ok"])
        self.assertEqual(val_env["data"], {"project": "demo", "task_count": 1})

        # 2) 同键并发 init：两个子进程用文件屏障同步起跑，验证恰好一个新建、无损坏绑定与重复运行
        barrier = fixture.base / "barrier"
        barrier.mkdir()
        req_key = "Req-CrossProc-01"
        concurrent_snippet = """
import json, sys, time
from pathlib import Path
from src.cli import main
root, home, barrier = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
idx = sys.argv[4]
argv = json.loads(sys.argv[5])
(barrier / f"ready_{idx}").write_text("1", encoding="utf-8")
go = barrier / "go"
deadline = time.monotonic() + 20
while not go.exists():
    if time.monotonic() >= deadline:
        raise TimeoutError("barrier timeout")
    time.sleep(0.005)
raise SystemExit(main(argv, root=root, home=home))
"""
        init_argv = ["init", "--tasks", str(draft_path), "--request-id", req_key, "--json"]
        procs = [
            subprocess.Popen(
                [sys.executable, "-B", "-c", concurrent_snippet,
                 str(fixture.engine), str(fixture.home), str(barrier), str(i),
                 json.dumps(init_argv, ensure_ascii=False)],
                cwd=repo_root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
            )
            for i in range(2)
        ]
        deadline = time.monotonic() + 20
        while not ((barrier / "ready_0").exists() and (barrier / "ready_1").exists()):
            self.assertLess(time.monotonic(), deadline, "等待并发子进程就绪超时")
            time.sleep(0.005)
        (barrier / "go").write_text("go", encoding="utf-8")

        outcomes = []
        for p in procs:
            out, err = p.communicate(timeout=60)
            self.assertEqual(err, "")
            lines = out.splitlines()
            self.assertEqual(len(lines), 1, out)
            outcomes.append((p.returncode, json.loads(lines[0])))

        created = [env for c, env in outcomes if c == 0 and env["ok"] and not env["data"]["reused"]]
        self.assertEqual(len(created), 1, outcomes)
        rid = created[0]["data"]["run_id"]
        for c, env in outcomes:
            if c == 0:
                self.assertEqual(env["data"]["run_id"], rid)
            else:
                self.assertEqual(env["error"]["code"], "busy")
        run_dirs = [p.name for p in (fixture.home / "runs").iterdir() if p.is_dir()]
        self.assertEqual(run_dirs, [rid])

        # 3) 重复 init 返回相同 run_id 且 reused=true，不自动执行
        code, reuse_env = run_cli_proc(init_argv)
        self.assertEqual(code, 0, reuse_env)
        self.assertTrue(reuse_env["data"]["reused"])
        self.assertEqual(reuse_env["data"]["run_id"], rid)
        self.assertEqual(reuse_env["data"]["status"], "READY")
        self.assertFalse(counter_file.exists())

        # 4) 跨进程 run --json 执行一次完成，且再次重复 init 不重跑
        code, run_env = run_cli_proc(["run", rid, "--json"])
        self.assertEqual(code, 0, run_env)
        self.assertEqual(run_env["data"]["status"], "DONE")
        self.assertEqual(counter_file.read_text(encoding="utf-8"), "1")

        code, reuse_done = run_cli_proc(init_argv)
        self.assertEqual(code, 0, reuse_done)
        self.assertTrue(reuse_done["data"]["reused"])
        self.assertEqual(reuse_done["data"]["status"], "DONE")
        self.assertEqual(counter_file.read_text(encoding="utf-8"), "1")

        # 5) 独立进程只读 status --json 不暴露产物，wb result 返回冻结对象，修改原文件不影响返回
        code, status_env = run_cli_proc(["status", rid, "--json"])
        self.assertEqual(code, 0, status_env)
        self.assertEqual(status_env["data"]["status"], "DONE")
        self.assertNotIn(result_sentinel, json.dumps(status_env, ensure_ascii=False))

        code, result_env = run_cli_proc(["result", rid])
        self.assertEqual(code, 0, result_env)
        self.assertEqual(
            result_env["data"]["result"],
            {"ok": True, "stage": "final", "marker": result_sentinel},
        )
        fixture.put("out/result.json", '{"tampered": true}\n')
        code, result_again = run_cli_proc(["result", rid, "--json"])
        self.assertEqual(code, 0, result_again)
        self.assertEqual(result_again["data"], result_env["data"])
