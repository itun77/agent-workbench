import argparse
import contextlib
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.cli import KNOWN_COMMANDS, Progress, commands, main, parser, show
from src.config import ENGINE_ROOT
from src.engine import TRANSITIONS, run_test
from src.lock import file_lock, request_key_hash, request_lock
from src.models import Reason
from src.runners import RunResult, parse_result, route

if __package__:
    from .test_engine import impl_reply, review_reply
    from .test_git_ops import GitFixture
else:
    from test_engine import impl_reply, review_reply
    from test_git_ops import GitFixture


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
        self.assertIn(f'wb abort {RUN_ID} --reason "<原因>"', mutated_opts)
        self.assertIn(f'wb abort {RUN_ID} --reason "<原因>" --rollback', mutated_opts)

        rb_abort = commands(dict(s, pause_reason=Reason.ROLLBACK,
                                 recovery=dict(abort=True, to_start=True)))
        self.assertEqual(rb_abort, [
            f'wb abort {RUN_ID} --reason "<原因>" --rollback',
            f'wb abort {RUN_ID} --reason "<原因>"',
        ])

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

    def test_parser_requires_terminating_result(self):
        ok = review_reply(summary="ok")
        for text in ["", "PASS", ok + "\nmore", ok + "\n" + ok, "VERDICT: PASS\nSUMMARY: ok",
                     review_reply(summary="   ")]:
            with self.assertRaises(ValueError):
                parse_result(text.encode(), "REVIEW")
        reply = "\x1b[31m" + review_reply("REJECT", "错误").replace("\n", "\r\n") + "\x1b[0m\n"
        self.assertEqual(parse_result(reply.encode(), "REVIEW")["verdict"], "REJECT")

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

    def test_skill_read_only_local_merge_and_error_handling(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder).resolve()
            engine = base / "engine"
            home = base / "home"
            (engine / "prompts").mkdir(parents=True)
            (engine / "examples").mkdir(parents=True)
            shutil.copyfile(ENGINE_ROOT / "config.toml", engine / "config.toml")
            shutil.copyfile(ENGINE_ROOT / "prompts/plan_skill.md", engine / "prompts/plan_skill.md")
            shutil.copyfile(ENGINE_ROOT / "examples/demo.json", engine / "examples/demo.json")
            guide_text = (engine / "prompts/plan_skill.md").read_text(encoding="utf-8")
            example_text = (engine / "examples/demo.json").read_text(encoding="utf-8")

            def invoke(argv):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = main(argv, root=engine, home=home)
                return code, out.getvalue(), err.getvalue()

            # 1) home 不存在时保持严格只读，不创建任何目录，且不泄露本机路径或 runner cmd 明细
            code, text_out, text_err = invoke(["skill"])
            self.assertEqual(code, 0)
            self.assertEqual(text_err, "")
            self.assertFalse(home.exists())
            self.assertIn(guide_text.rstrip("\r\n"), text_out)
            self.assertIn(example_text.rstrip("\r\n"), text_out)
            self.assertLess(text_out.index("- codex "), text_out.index("- neon "))
            for leaked in (str(engine), str(home), "approval_policy=never", "stream-json"):
                self.assertNotIn(leaked, text_out)

            code, json_out, json_err = invoke(["skill", "--json"])
            self.assertEqual(code, 0)
            self.assertEqual(json_err, "")
            self.assertFalse(home.exists())
            self.assertEqual(len(json_out.splitlines()), 1)
            payload = json.loads(json_out)
            self.assertEqual(payload["version"], 1)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["command"], "skill")
            self.assertIsNone(payload["error"])
            data = payload["data"]
            self.assertEqual(set(data.keys()), {"guide", "roles", "profiles", "example"})
            self.assertEqual(data["guide"], guide_text)
            self.assertEqual(data["example"], json.loads(example_text))
            self.assertEqual(list(data["profiles"].keys()), sorted(data["profiles"].keys()))
            self.assertEqual(data["roles"], {
                "implement": {"runner": "gui_manual", "model": "", "enabled": True},
                "review": {"runner": "gui_manual", "model": "", "enabled": True},
            })
            for prof in data["profiles"].values():
                self.assertEqual(set(prof.keys()), {"implement", "review", "enabled"})
                self.assertEqual(set(prof["implement"].keys()), {"runner", "model", "enabled"})
                self.assertEqual(set(prof["review"].keys()), {"runner", "model", "enabled"})
            for leaked in (str(engine), str(home), "approval_policy=never", "stream-json"):
                self.assertNotIn(leaked, json_out)

            # 2) 非 UTF-8 标准输出流下：文本模式平滑降级不报错，JSON 模式输出完整 UTF-8
            raw_text = io.BytesIO()
            ascii_text = io.TextIOWrapper(raw_text, encoding="ascii")
            with contextlib.redirect_stdout(ascii_text), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(main(["skill"], root=engine, home=home), 0)
            self.assertIn("examples/demo.json", raw_text.getvalue().decode("ascii"))
            self.assertFalse(home.exists())

            raw_json = io.BytesIO()
            ascii_json = io.TextIOWrapper(raw_json, encoding="ascii")
            with contextlib.redirect_stdout(ascii_json), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(main(["skill", "--json"], root=engine, home=home), 0)
            self.assertEqual(json.loads(raw_json.getvalue().decode("utf-8"))["data"]["guide"], guide_text)

            # 3) 合并合成 config.local.toml：反映覆盖角色与 enabled 状态，且不触碰 projects/runs/requests/data
            for sub in ("projects", "runs", "requests", "data"):
                (home / sub).mkdir(parents=True)
                (home / sub / "broken.toml").write_text("=not-valid-toml", encoding="utf-8")
            (home / "config.local.toml").write_text("""
[roles.review]
runner = "codex_cli"
model = "custom-review"

[profiles.a_enabled]
implement = {runner = "gui_manual", model = ""}
review = {runner = "codex_cli", model = "custom-review"}

[profiles.z_disabled]
implement = {runner = "claude_cli", model = ""}
review = {runner = "codex_cli", model = "custom-review"}
""", encoding="utf-8")
            code, json_out, json_err = invoke(["skill", "--json"])
            self.assertEqual(code, 0)
            self.assertEqual(json_err, "")
            merged = json.loads(json_out)["data"]
            self.assertEqual(merged["roles"]["review"], {
                "runner": "codex_cli", "model": "custom-review", "enabled": True,
            })
            self.assertEqual(list(merged["profiles"].keys()), sorted(merged["profiles"].keys()))
            self.assertTrue(merged["profiles"]["a_enabled"]["enabled"])
            self.assertFalse(merged["profiles"]["z_disabled"]["enabled"])
            self.assertFalse(merged["profiles"]["z_disabled"]["implement"]["enabled"])
            self.assertTrue(merged["profiles"]["z_disabled"]["review"]["enabled"])

            code, text_out, text_err = invoke(["skill"])
            self.assertEqual(code, 0)
            self.assertEqual(text_err, "")
            self.assertIn("- z_disabled (enabled=false):", text_out)
            self.assertIn("runner=claude_cli, model=(默认), enabled=false", text_out)

            # 帮助与禁用 --json 缩写保持与现有子命令一致
            code, help_out, help_err = invoke(["skill", "--help"])
            self.assertEqual(code, 0)
            self.assertIn("--json", help_out)
            self.assertEqual(help_err, "")
            code, abbr_out, abbr_err = invoke(["skill", "--j"])
            self.assertEqual(code, 1)
            self.assertEqual(abbr_out, "")
            self.assertIn("--j", abbr_err)

            # 4) 配置损坏或内置规程缺失/链接越界 -> 退出码 1，JSON 返回 operation_failed 且不泄露路径
            (home / "config.local.toml").write_text('[roles.review]\nmodel = "bad & model"\n', encoding="utf-8")
            code, bad_out, bad_err = invoke(["skill"])
            self.assertEqual(code, 1)
            self.assertEqual(bad_out, "")
            self.assertNotEqual(bad_err, "")
            code, bad_json, bad_jerr = invoke(["skill", "--json"])
            self.assertEqual(code, 1)
            self.assertEqual(bad_jerr, "")
            bad_res = json.loads(bad_json)
            self.assertFalse(bad_res["ok"])
            self.assertEqual(bad_res["command"], "skill")
            self.assertIsNone(bad_res["data"])
            self.assertEqual(bad_res["error"]["code"], "operation_failed")
            self.assertNotIn(str(home), bad_json)
            self.assertNotIn(str(engine), bad_json)

            (home / "config.local.toml").unlink()
            with patch("src.config.is_link", return_value=True):
                code, link_json, link_err = invoke(["skill", "--json"])
            self.assertEqual(code, 1)
            self.assertEqual(link_err, "")
            self.assertEqual(json.loads(link_json)["error"]["code"], "operation_failed")

            (engine / "prompts/plan_skill.md").unlink()
            code, miss_json, miss_err = invoke(["skill", "--json"])
            self.assertEqual(code, 1)
            self.assertEqual(miss_err, "")
            self.assertEqual(json.loads(miss_json)["error"]["code"], "operation_failed")
            self.assertNotIn(str(engine), miss_json)

    def test_cli_commands_and_docs_contract_sync(self):
        subparsers = next(a for a in parser()._actions if isinstance(a, argparse._SubParsersAction))
        parser_cmds = set(subparsers.choices.keys())
        self.assertEqual(set(KNOWN_COMMANDS), parser_cmds)

        # 解析 docs/cli.md 常用子命令表，确保文档、KNOWN_COMMANDS 与 parser() 三方集合一致
        cli_doc = (ENGINE_ROOT / "docs/cli.md").read_text(encoding="utf-8")
        match = re.search(r"^## 常用子命令\s*\n(.*?)(?=^## |\Z)", cli_doc, re.M | re.S)
        self.assertIsNotNone(match, "docs/cli.md 缺少常用子命令章节")
        doc_cmds = set(re.findall(r"^\|\s*`wb\s+([a-z]+)\b", match.group(1), re.M))
        self.assertEqual(doc_cmds, parser_cmds)
        self.assertEqual(doc_cmds, set(KNOWN_COMMANDS))

        # 核对支持 --json 的子命令在 docs/cli.md 均有记录
        json_cmds = {
            name for name, sub in subparsers.choices.items()
            if any("--json" in opt.option_strings for opt in sub._actions)
        }
        json_section = re.search(r"^## 结构化 JSON 接口.*?\Z", cli_doc, re.M | re.S)
        self.assertIsNotNone(json_section)
        for cmd in json_cmds:
            self.assertRegex(json_section.group(0), rf"`wb\s+{re.escape(cmd)}\b[^`]*--json")


PASS_VERDICT = review_reply(summary="审查通过")
SNAPSHOT_KEYS = {
    "run_id", "project", "status", "current_step", "current_task_id",
    "done", "total", "pause_reason", "tasks",
}


class _MockRunner:
    def __init__(self, actions):
        self.actions = list(actions)

    def factory(self, name, config):
        return self

    def run(self, prompt, workdir, output_file, model, timeout_sec, step):
        action = self.actions.pop(0)
        if callable(action):
            action = action()
        if action == "WAIT":
            return RunResult("WAITING_MANUAL", None, output_file, 0)
        if isinstance(action, tuple):
            code, text = action
        else:
            code, text = 0, action
        if text is not None:
            output_file.write_text(text, encoding="utf-8")
        return RunResult("FAILED" if code else "OK", code, output_file, 0.1)


class CLIJson(GitFixture):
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
        self._configure()
        self.draft = self.base / "tasks.json"
        self._write_tasks([
            {"id": "T1", "title": "中文任务一", "goal": "实现一", "allowed_files": ["a.txt"], "acceptance": ["验收一"]},
            {"id": "T2", "title": "中文任务二", "goal": "实现二", "allowed_files": ["a.txt"], "acceptance": ["验收二"]},
        ])

    def _configure(self, test="print('OK')", final="print('FULL')", timeout=10):
        def argv(code):
            return json.dumps([sys.executable, "-c", code], ensure_ascii=False)

        self.config.write_text(f"""
name = "demo"
workspace = "{self.root.as_posix()}"
max_revisions = 2
test_timeout_sec = {timeout}
untracked_max_mb = 1
diff_max_bytes = 200000
generated_files = ["auto.lock"]
default_suite = "unit"
final_suites = ["full"]
[test_suites]
unit = {argv(test)}
full = {argv(final)}
""", encoding="utf-8")

    def _write_tasks(self, tasks):
        payload = {
            "schema_version": "1",
            "project": "demo",
            "title": "示例计划",
            "global_constraints": ["保持兼容"],
            "tasks": tasks,
        }
        self.draft.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    def _invoke(self, argv, *, factory=None, home=None, root=None):
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(argv, root=root or self.engine, home=home or self.home, factory=factory)
        return code, out.getvalue(), err.getvalue()

    def _parse_json_line(self, raw):
        self.assertTrue(raw.endswith("\n"), repr(raw))
        self.assertEqual(len(raw.splitlines()), 1, repr(raw))
        self.assertNotIn("\x1b", raw)
        return json.loads(raw)

    def test_decision_json_and_status(self):
        _, out, _ = self._invoke(["init", "--tasks", str(self.draft), "--json"])
        rid = self._parse_json_line(out)["data"]["run_id"]
        runner = _MockRunner([impl_reply("NEED_DECISION", "请确认职责"), "WAIT"])
        code, out, err = self._invoke(["run", rid, "--json"], factory=runner.factory)
        self.assertEqual((code, err), (2, ""))
        data = self._parse_json_line(out)["data"]
        self.assertEqual(set(data), SNAPSHOT_KEYS)
        self.assertEqual(data["pause_reason"], "need_decision")
        _, out, _ = self._invoke(["status", rid])
        self.assertIn("请确认职责", out)
        self.assertIn("--from implement --reason", out)
        self.assertNotIn("wb approve", out)
        code, out, err = self._invoke(["run", rid, "--from", "implement", "--reason", "使用原规则",
                                      "--runner", "gui_manual", "--json"], factory=runner.factory)
        self.assertEqual((code, err), (3, ""))
        self.assertEqual(self._parse_json_line(out)["data"]["status"], "WAITING_MANUAL")

    def test_json_lifecycle_repair_terminal_and_no_progress(self):
        # 在 init 前配置 final 套件：只有最终文件内容为 fixed 时通过，便于触发 FINAL 失败与修复任务 R1
        self._configure(
            final="import pathlib, sys; sys.exit(0 if pathlib.Path('a.txt').read_text(encoding='utf-8') == 'fixed' else 1)",
        )
        # validate --json
        code, out, err = self._invoke(["validate", str(self.draft), "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        res = self._parse_json_line(out)
        self.assertEqual(res, {
            "version": 1, "ok": True, "command": "validate",
            "data": {"project": "demo", "task_count": 2}, "error": None,
        })
        self.assertNotIn(str(self.root), out)

        # init --json
        code, out, err = self._invoke(["init", "--tasks", str(self.draft), "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        init_res = self._parse_json_line(out)
        self.assertTrue(init_res["ok"])
        self.assertEqual(init_res["command"], "init")
        self.assertIsNone(init_res["error"])
        self.assertEqual(set(init_res["data"].keys()), SNAPSHOT_KEYS | {"reused"})
        self.assertFalse(init_res["data"]["reused"])
        rid = init_res["data"]["run_id"]
        self.assertEqual(init_res["data"]["status"], "READY")
        self.assertEqual(init_res["data"]["current_step"], "IMPLEMENT")
        self.assertEqual(init_res["data"]["current_task_id"], "T1")
        self.assertEqual(init_res["data"]["done"], 0)
        self.assertEqual(init_res["data"]["total"], 2)
        self.assertEqual(init_res["data"]["tasks"], [
            {"id": "T1", "title": "中文任务一", "status": "PENDING", "round": 1},
            {"id": "T2", "title": "中文任务二", "status": "PENDING", "round": 1},
        ])

        # status --json on READY
        code, out, err = self._invoke(["status", rid, "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertEqual(
            self._parse_json_line(out)["data"],
            {k: v for k, v in init_res["data"].items() if k != "reused"},
        )

        # run --json: WAITING_MANUAL -> exit 3, ok=True, 且不启动 Progress
        wait_runner = _MockRunner(["WAIT"])
        with patch("src.cli.Progress", side_effect=AssertionError("JSON 模式不应启动 Progress")):
            code, out, err = self._invoke(["run", rid, "--json"], factory=wait_runner.factory)
        self.assertEqual(code, 3)
        self.assertEqual(err, "")
        wait_res = self._parse_json_line(out)
        self.assertTrue(wait_res["ok"])
        self.assertEqual(wait_res["data"]["status"], "WAITING_MANUAL")
        self.assertEqual(wait_res["data"]["current_task_id"], "T1")

        # 模拟最终回归失败触发 PAUSED(FINAL)，再通过 --from implement 生成修复任务 R1 并完成
        self.put("a.txt", "v1")
        fail_final_runner = _MockRunner([
            PASS_VERDICT,
            lambda: (self.put("a.txt", "v2"), impl_reply())[1],
            PASS_VERDICT,
        ])
        with patch("src.cli.Progress", side_effect=AssertionError("JSON 模式不应启动 Progress")):
            code, out, err = self._invoke(["run", rid, "--json"], factory=fail_final_runner.factory)
        self.assertEqual(code, 2)
        self.assertEqual(err, "")
        paused_res = self._parse_json_line(out)
        self.assertTrue(paused_res["ok"])
        self.assertEqual(paused_res["data"]["status"], "PAUSED")
        self.assertEqual(paused_res["data"]["current_step"], "FINAL")
        self.assertIsNone(paused_res["data"]["current_task_id"])
        self.assertEqual(paused_res["data"]["pause_reason"], Reason.FINAL_FAILED)
        self.assertEqual(paused_res["data"]["done"], 2)
        self.assertEqual(paused_res["data"]["total"], 2)

        # status --json 查询暂停态仍退出 0
        code, out, err = self._invoke(["status", rid, "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(self._parse_json_line(out)["data"], paused_res["data"])

        # 启动修复任务 R1 并完成
        repair_runner = _MockRunner([
            lambda: (self.put("a.txt", "fixed"), impl_reply())[1],
            PASS_VERDICT,
        ])
        with patch("src.cli.Progress", side_effect=AssertionError("JSON 模式不应启动 Progress")):
            code, out, err = self._invoke(
                ["run", rid, "--from", "implement", "--json"], factory=repair_runner.factory,
            )
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        done_res = self._parse_json_line(out)
        self.assertTrue(done_res["ok"])
        self.assertEqual(done_res["data"]["status"], "DONE")
        self.assertEqual(done_res["data"]["current_step"], "FINAL")
        self.assertIsNone(done_res["data"]["current_task_id"])
        self.assertEqual(done_res["data"]["done"], 3)
        self.assertEqual(done_res["data"]["total"], 3)
        self.assertEqual([t["id"] for t in done_res["data"]["tasks"]], ["T1", "T2", "R1"])
        self.assertEqual(done_res["data"]["tasks"][2]["status"], "DONE")

        # 对已 DONE 的运行不带附加参数执行 run --json 按现有语义 ok=true、退出 0
        code, out, err = self._invoke(["run", rid, "--json"])
        self.assertEqual(code, 0)
        self.assertTrue(self._parse_json_line(out)["ok"])
        self.assertEqual(self._parse_json_line(out)["data"]["status"], "DONE")

        # 对已 DONE 的运行带启动附加选项执行 run --json 返回 invalid_state、退出 1
        code, out, err = self._invoke(["run", rid, "--from", "test", "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(err, "")
        err_res = self._parse_json_line(out)
        self.assertFalse(err_res["ok"])
        self.assertIsNone(err_res["data"])
        self.assertEqual(err_res["error"]["code"], "invalid_state")

    def test_aborted_and_running_snapshot_preserve_step(self):
        self._write_tasks([
            {"id": "T1", "title": "中文任务一", "goal": "实现一", "allowed_files": ["a.txt"], "acceptance": ["验收一"]},
        ])
        code, out, _ = self._invoke(["init", "--tasks", str(self.draft), "--json"])
        self.assertEqual(code, 0)
        rid = self._parse_json_line(out)["data"]["run_id"]

        # 模拟外部进程保存的 RUNNING 状态：status --json 原样返回最近保存进度
        state_path = self.home / "runs" / rid / "state.json"
        saved = json.loads(state_path.read_text(encoding="utf-8"))
        saved["status"] = "RUNNING"
        saved["current_step"] = "TEST"
        saved["tasks"]["T1"]["status"] = "IN_PROGRESS"
        state_path.write_text(json.dumps(saved, ensure_ascii=False), encoding="utf-8")
        code, out, _ = self._invoke(["status", rid, "--json"])
        self.assertEqual(code, 0)
        snap = self._parse_json_line(out)["data"]
        self.assertEqual(snap["status"], "RUNNING")
        self.assertEqual(snap["current_step"], "TEST")
        self.assertEqual(snap["current_task_id"], "T1")

        # 中止运行：缺少或空白 --reason 被拒绝，填写原因后写入 state / summary.md / history.jsonl
        saved["status"] = "READY"
        saved["current_step"] = "IMPLEMENT"
        state_path.write_text(json.dumps(saved, ensure_ascii=False), encoding="utf-8")
        code, _, _ = self._invoke(["abort", rid])
        self.assertEqual(code, 1)
        code, _, err = self._invoke(["abort", rid, "--reason", "   "])
        self.assertEqual(code, 1)
        self.assertIn("原因", err)
        self.assertEqual(json.loads(state_path.read_text(encoding="utf-8"))["status"], "READY")

        abort_reason = "任务拆分调整，终止当前运行"
        code, abort_out, abort_err = self._invoke(["abort", rid, "--reason", abort_reason])
        self.assertEqual(code, 0, abort_err)
        self.assertIn(abort_reason, abort_out)
        self.assertEqual(json.loads(state_path.read_text(encoding="utf-8"))["abort_reason"], abort_reason)
        summary_lines = (self.home / "runs" / rid / "summary.md").read_text(encoding="utf-8").splitlines()
        self.assertEqual(summary_lines[0], "# 示例计划 · ABORTED")
        self.assertIn(f"中止原因：{abort_reason}", summary_lines[1:7])
        history_rows = [json.loads(line) for line in (self.home / "data/history.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(history_rows[-1]["status"], "ABORTED")
        self.assertEqual(history_rows[-1]["abort_reason"], abort_reason)

        code, out, _ = self._invoke(["status", rid, "--json"])
        self.assertEqual(code, 0)
        aborted = self._parse_json_line(out)["data"]
        self.assertEqual(aborted["status"], "ABORTED")
        self.assertEqual(aborted["current_step"], "IMPLEMENT")
        self.assertIsNone(aborted["current_task_id"])

        code, out, _ = self._invoke(["run", rid, "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(self._parse_json_line(out)["data"], aborted)

    def test_stdout_isolation_sentinel_and_utf8_on_ascii_stream(self):
        self._write_tasks([
            {"id": "T1", "title": "中文哨兵任务", "goal": "验证隔离", "allowed_files": ["a.txt"], "acceptance": ["无污染"]},
        ])
        code, out, _ = self._invoke(["init", "--tasks", str(self.draft), "--json"])
        self.assertEqual(code, 0)
        rid = self._parse_json_line(out)["data"]["run_id"]

        def noisy_fail():
            print("SENSITIVE_STDOUT_SENTINEL")
            logger.warning("SENSITIVE_HANDLER_SENTINEL")
            os.write(1, b"SENSITIVE_FD1_SENTINEL\n")
            return (1, "SENSITIVE_RUNNER_SECRET " + str(self.root))

        runner = _MockRunner([noisy_fail])
        raw = io.BytesIO()
        ascii_stdout = io.TextIOWrapper(raw, encoding="ascii")
        err = io.StringIO()
        logger = logging.getLogger("wb.test.sentinel")
        logger.setLevel(logging.WARNING)
        logger.propagate = False
        handler = logging.StreamHandler(ascii_stdout)
        logger.addHandler(handler)
        try:
            with contextlib.redirect_stdout(ascii_stdout), contextlib.redirect_stderr(err):
                code = main(["run", rid, "--json"], root=self.engine, home=self.home, factory=runner.factory)
        finally:
            logger.removeHandler(handler)
        self.assertEqual(code, 2)
        self.assertEqual(err.getvalue(), "")
        text = raw.getvalue().decode("utf-8")
        res = self._parse_json_line(text)
        self.assertTrue(res["ok"])
        self.assertEqual(res["data"]["status"], "PAUSED")
        self.assertEqual(res["data"]["pause_reason"], Reason.RUNNER_FAILED)
        self.assertEqual(res["data"]["tasks"][0]["title"], "中文哨兵任务")
        for secret in (
            "SENSITIVE_STDOUT_SENTINEL",
            "SENSITIVE_HANDLER_SENTINEL",
            "SENSITIVE_FD1_SENTINEL",
            "SENSITIVE_RUNNER_SECRET",
            str(self.root),
            str(self.home),
        ):
            self.assertNotIn(secret, text)

    def test_error_codes_sanitization_and_no_side_effects(self):
        empty_home = self.base / "unused_home"

        # status --json 缺编号 / 非法编号 / 不存在编号：均不创建目录或锁
        for argv, expected_cmd, expected_code in [
            (["status", "--json"], "status", "invalid_arguments"),
            (["status", "../escape", "--json"], "status", "invalid_arguments"),
            (["status", "20260101-1", "--json"], "status", "invalid_arguments"),
            (["run", "../escape", "--json"], "run", "invalid_arguments"),
            (["status", "20260101-999", "--json"], "status", "not_found"),
            (["run", "20260101-999", "--json"], "run", "not_found"),
            (["validate", "--json"], "validate", "invalid_arguments"),
            (["init", "--json"], "init", "invalid_arguments"),
            (["run", "20260101-001", "--from", "bad", "--json"], "run", "invalid_arguments"),
            (["run", "20260101-001", "--unknown", "--json"], "run", "invalid_arguments"),
            (["stats", "--json"], "stats", "invalid_arguments"),
            (["--json"], None, "invalid_arguments"),
        ]:
            code, out, err = self._invoke(argv, home=empty_home)
            self.assertEqual(code, 1, argv)
            self.assertEqual(err, "", argv)
            res = self._parse_json_line(out)
            self.assertEqual(res["version"], 1)
            self.assertFalse(res["ok"])
            self.assertEqual(res["command"], expected_cmd)
            self.assertIsNone(res["data"])
            self.assertEqual(res["error"]["code"], expected_code, argv)
            self.assertNotIn("escape", res["error"]["message"])
            self.assertNotIn(str(empty_home), out)
        self.assertFalse(empty_home.exists())

        # 非法编号在触碰路径前即被拒绝
        with patch("src.cli.checked_path", side_effect=AssertionError("非法编号不应触碰路径")):
            code, out, _ = self._invoke(["run", "../evil", "--json"])
            self.assertEqual(code, 1)
            self.assertEqual(self._parse_json_line(out)["error"]["code"], "invalid_arguments")

        # invalid_tasks
        bad_file = self.base / "bad_tasks.json"
        bad_file.write_text("{not-json", encoding="utf-8")
        for argv in [
            ["validate", str(bad_file), "--json"],
            ["validate", str(self.base / "missing.json"), "--json"],
            ["init", "--tasks", str(bad_file), "--json"],
        ]:
            code, out, err = self._invoke(argv)
            self.assertEqual(code, 1)
            self.assertEqual(err, "")
            res = self._parse_json_line(out)
            self.assertEqual(res["error"]["code"], "invalid_tasks")
            self.assertNotIn(str(self.base), out)

        # init 脏工作区 -> invalid_state
        self.put("dirty.txt", "untracked")
        code, out, err = self._invoke(["init", "--tasks", str(self.draft), "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(err, "")
        res = self._parse_json_line(out)
        self.assertEqual(res["error"]["code"], "invalid_state")
        self.assertNotIn("dirty.txt", out)
        (self.root / "dirty.txt").unlink()

        # init 成功后再 init 触发 busy，持 run.lock 时 run 触发 busy
        code, out, _ = self._invoke(["init", "--tasks", str(self.draft), "--json"])
        self.assertEqual(code, 0)
        rid = self._parse_json_line(out)["data"]["run_id"]

        code, out, err = self._invoke(["init", "--tasks", str(self.draft), "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(err, "")
        res = self._parse_json_line(out)
        self.assertEqual(res["error"]["code"], "busy")
        self.assertNotIn(str(self.home), out)

        with file_lock(self.home / "runs" / rid / "run.lock"):
            code, out, err = self._invoke(["run", rid, "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(err, "")
        self.assertEqual(self._parse_json_line(out)["error"]["code"], "busy")

        # run 非法 profile 参数 -> invalid_arguments
        code, out, err = self._invoke(["run", rid, "--profile", "secret_profile", "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(err, "")
        res = self._parse_json_line(out)
        self.assertEqual(res["error"]["code"], "invalid_arguments")
        self.assertNotIn("secret_profile", out)

        # 损坏 state.json -> invalid_state
        state_path = self.home / "runs" / rid / "state.json"
        state_path.write_text("{broken", encoding="utf-8")
        code, out, err = self._invoke(["status", rid, "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(err, "")
        self.assertEqual(self._parse_json_line(out)["error"]["code"], "invalid_state")

        # 引擎配置缺失 -> operation_failed
        missing_engine = self.base / "missing_engine"
        code, out, err = self._invoke(["validate", str(self.draft), "--json"], root=missing_engine)
        self.assertEqual(code, 1)
        self.assertEqual(err, "")
        res = self._parse_json_line(out)
        self.assertEqual(res["error"]["code"], "operation_failed")
        self.assertNotIn(str(missing_engine), out)

    def test_help_and_legacy_text_compatibility(self):
        # 显式帮助仍走正常帮助
        for argv in [["validate", "--help"], ["status", "--json", "--help"], ["run", "--help"]]:
            code, out, err = self._invoke(argv)
            self.assertEqual(code, 0)
            self.assertIn("usage: wb", out)
            self.assertEqual(err, "")

        # 无 --json 的旧版文本行为保持兼容
        code, out, err = self._invoke(["validate", str(self.draft)])
        self.assertEqual(code, 0)
        self.assertIn("项任务校验通过", out)
        self.assertEqual(err, "")

        code, out, err = self._invoke(["init", "--tasks", str(self.draft)])
        self.assertEqual(code, 0)
        self.assertIn("wb run ", out)
        self.assertEqual(err, "")
        rid = out.splitlines()[0].split()[0]

        code, out, err = self._invoke(["status", rid])
        self.assertEqual(code, 0)
        self.assertIn("-- READY / IMPLEMENT --", out)
        self.assertEqual(err, "")

        code, out, err = self._invoke(["stats", "--project", "demo"])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")

        # 帮助输出仍包含 --json 选项说明
        for argv in [["validate", "--help"], ["init", "--help"], ["status", "--help"], ["run", "--help"]]:
            code, out, err = self._invoke(argv)
            self.assertEqual(code, 0, argv)
            self.assertIn("--json", out, argv)
            self.assertEqual(err, "", argv)

    def test_legacy_option_abbreviation_compatibility(self):
        # 保留原有长选项缩写兼容（独立于完整选项的文本兼容用例）
        code, out, err = self._invoke(["init", "--task", str(self.draft)])
        self.assertEqual(code, 0)
        self.assertIn("wb run ", out)
        self.assertEqual(err, "")

        code, out, err = self._invoke(["stats", "--proj", "demo"])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")

    def test_json_flag_abbreviation_rejected(self):
        # 禁止长选项缩写匹配 --json，避免未显式指定 --json 时启动 JSON 模式或意外执行 run
        code, out, _ = self._invoke(["init", "--tasks", str(self.draft), "--json"])
        self.assertEqual(code, 0)
        rid = self._parse_json_line(out)["data"]["run_id"]

        runner = _MockRunner([lambda: self.fail("缩写 --j 不应启动运行")])
        for argv in [
            ["run", rid, "--j"],
            ["status", rid, "--j"],
            ["validate", str(self.draft), "--j"],
            ["init", "--tasks", str(self.draft), "--j"],
        ]:
            code, out, err = self._invoke(argv, factory=runner.factory)
            self.assertEqual(code, 1, argv)
            self.assertEqual(out, "", argv)
            self.assertIn("--j", err, argv)

    def test_init_json_post_ready_retire_refs_failure_reports_verified_run_id(self):
        from src.engine import Engine

        self._write_tasks([
            {"id": "T1", "title": "后置失败恢复任务", "goal": "验证运行编号回传", "allowed_files": ["a.txt"], "acceptance": ["可继续推进"]},
        ])

        # 1) READY 持久化后 _retire_refs 抛出不同类型异常，均应返回脱敏 operation_failed 并附带核验通过的 error.run_id
        for idx, exc in enumerate([
            OSError("SENSITIVE_RETIRE_OS_ERR " + str(self.root)),
            ValueError("SENSITIVE_RETIRE_VAL_ERR " + str(self.home)),
        ]):
            with patch.object(Engine, "_retire_refs", side_effect=exc):
                code, out, err = self._invoke(["init", "--tasks", str(self.draft), "--json"])
            self.assertEqual(code, 1, idx)
            self.assertEqual(err, "", idx)
            res = self._parse_json_line(out)
            self.assertEqual(res["version"], 1, idx)
            self.assertFalse(res["ok"], idx)
            self.assertEqual(res["command"], "init", idx)
            self.assertIsNone(res["data"], idx)
            self.assertEqual(res["error"]["code"], "operation_failed", idx)
            self.assertEqual(set(res["error"].keys()), {"code", "message", "run_id"}, idx)
            rid = res["error"]["run_id"]
            self.assertRegex(rid, r"^[0-9]{8}-[0-9]{3,}$", idx)
            for secret in ("SENSITIVE_RETIRE_OS_ERR", "SENSITIVE_RETIRE_VAL_ERR", str(self.root), str(self.home)):
                self.assertNotIn(secret, out, idx)

            # 凭返回的 run_id 可查询 READY 快照并正常推进至 DONE 释放锁
            s_code, s_out, s_err = self._invoke(["status", rid, "--json"])
            self.assertEqual(s_code, 0, idx)
            self.assertEqual(s_err, "", idx)
            self.assertEqual(self._parse_json_line(s_out)["data"]["status"], "READY", idx)

            runner = _MockRunner([
                lambda i=idx: (self.put("a.txt", f"fixed-{i}"), impl_reply())[1],
                PASS_VERDICT,
            ])
            r_code, r_out, r_err = self._invoke(["run", rid, "--json"], factory=runner.factory)
            self.assertEqual(r_code, 0, (idx, r_out))
            self.assertEqual(r_err, "", idx)
            self.assertEqual(self._parse_json_line(r_out)["data"]["status"], "DONE", idx)
            self.git("checkout", "--", "a.txt")

        # 2) 后置失败时若工作区锁已丢失（核验不一致），不得附带 error.run_id
        def drop_lock_and_fail(engine_self, repo):
            (repo.common_dir / "wb.lock").unlink()
            raise OSError("SENSITIVE_DROPPED_LOCK_ERR")

        with patch.object(Engine, "_retire_refs", autospec=True, side_effect=drop_lock_and_fail):
            code, out, err = self._invoke(["init", "--tasks", str(self.draft), "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(err, "")
        res = self._parse_json_line(out)
        self.assertFalse(res["ok"])
        self.assertIsNone(res["data"])
        self.assertEqual(res["error"]["code"], "operation_failed")
        self.assertEqual(set(res["error"].keys()), {"code", "message"})
        self.assertNotIn("SENSITIVE_DROPPED_LOCK_ERR", out)

    def _create_project_repo(self, name):
        ws = self.base / f"ws_{name}"
        ws.mkdir()
        for args in [
            ["init"],
            ["config", "user.name", "Test"],
            ["config", "user.email", "test@example.com"],
        ]:
            subprocess.run(["git", "-C", str(ws), *args], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        (ws / "a.txt").write_text("init\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(ws), "add", "a.txt"], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(["git", "-C", str(ws), "commit", "-m", "init"], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        argv_ok = json.dumps([sys.executable, "-c", "print('OK')"], ensure_ascii=False)
        (self.home / "projects" / f"{name}.toml").write_text(f"""
name = "{name}"
workspace = "{ws.as_posix()}"
max_revisions = 2
test_timeout_sec = 10
untracked_max_mb = 1
diff_max_bytes = 200000
generated_files = ["auto.lock"]
default_suite = "unit"
final_suites = ["full"]
[test_suites]
unit = {argv_ok}
full = {argv_ok}
""", encoding="utf-8")
        return ws

    def test_init_request_id_validation_case_sensitivity_and_no_registry_without_id(self):
        # 1) 非法请求编号在任何状态变更前返回 invalid_arguments，且不建 requests/runs 目录
        for bad_id in ["", "a" * 129, ".lead", "_lead", "-lead", "has space", "a/b", "../x", "请求1"]:
            code, out, err = self._invoke(["init", "--tasks", str(self.draft), "--request-id", bad_id, "--json"])
            self.assertEqual(code, 1, repr(bad_id))
            self.assertEqual(err, "", repr(bad_id))
            res = self._parse_json_line(out)
            self.assertFalse(res["ok"], repr(bad_id))
            self.assertIsNone(res["data"], repr(bad_id))
            self.assertEqual(res["command"], "init", repr(bad_id))
            self.assertEqual(res["error"]["code"], "invalid_arguments", repr(bad_id))
        self.assertFalse((self.home / "requests").exists())
        self.assertFalse((self.home / "runs").exists())

        # 2) 无 --request-id：reused=False 且不创建 requests 目录
        code, out, err = self._invoke(["init", "--tasks", str(self.draft), "--json"])
        self.assertEqual(code, 0, out)
        self.assertEqual(err, "")
        no_id_res = self._parse_json_line(out)
        self.assertTrue(no_id_res["ok"])
        self.assertFalse(no_id_res["data"]["reused"])
        self.assertFalse((self.home / "requests").exists())
        self.assertEqual(self._invoke(["abort", no_id_res["data"]["run_id"], "--reason", "测试中止"])[0], 0)

        # 3) 合法边界编号（1 字符与 128 字符）及严格区分大小写（Req-1 与 req-1 互不冲突）
        long_id = "0" + "a._-" * 31 + "XYZ"
        self.assertEqual(len(long_id), 128)
        rids = []
        for valid_id in ["a", "A", long_id]:
            code, out, err = self._invoke(["init", "--tasks", str(self.draft), "--request-id", valid_id, "--json"])
            self.assertEqual(code, 0, (valid_id, out))
            self.assertEqual(err, "")
            res = self._parse_json_line(out)
            self.assertTrue(res["ok"])
            self.assertFalse(res["data"]["reused"])
            rids.append(res["data"]["run_id"])
            self.assertEqual(self._invoke(["abort", res["data"]["run_id"], "--reason", "测试中止"])[0], 0)
        self.assertEqual(len(set(rids)), 3)
        # 绑定文件名使用哈希，不含原始请求编号或项目名明文
        for valid_id in ["a", "A", long_id]:
            expected_file = self.home / "requests" / f"{request_key_hash('demo', valid_id)}.json"
            self.assertTrue(expected_file.is_file())

    def test_init_request_id_retry_across_lifecycle_and_conflicts(self):
        self._write_tasks([
            {"id": "T1", "title": "中文任务一", "goal": "实现一", "allowed_files": ["a.txt"], "acceptance": ["验收一"]},
        ])
        req_id = "Req.Lifecycle_01-a"
        code, out, err = self._invoke(["init", "--tasks", str(self.draft), "--request-id", req_id, "--json"])
        self.assertEqual(code, 0, out)
        self.assertEqual(err, "")
        first = self._parse_json_line(out)
        self.assertTrue(first["ok"])
        self.assertFalse(first["data"]["reused"])
        self.assertEqual(first["data"]["status"], "READY")
        rid = first["data"]["run_id"]
        run_dir = self.home / "runs" / rid
        binding_path = self.home / "requests" / f"{request_key_hash('demo', req_id)}.json"
        original_binding = binding_path.read_text(encoding="utf-8")

        # READY 持 run.lock 重试 -> reused=True 且不新建运行
        runs_before = sorted(p.name for p in (self.home / "runs").iterdir())
        with file_lock(run_dir / "run.lock"):
            code, out, err = self._invoke(["init", "--tasks", str(self.draft), "--request-id", req_id, "--json"])
        self.assertEqual(code, 0, out)
        self.assertEqual(err, "")
        reused_ready = self._parse_json_line(out)
        self.assertTrue(reused_ready["ok"])
        self.assertTrue(reused_ready["data"]["reused"])
        self.assertEqual(reused_ready["data"]["run_id"], rid)
        self.assertEqual(reused_ready["data"]["status"], "READY")
        self.assertEqual(sorted(p.name for p in (self.home / "runs").iterdir()), runs_before)

        # 文本模式重复 init 返回原 run_id 与已复用提示，且不提示 wb run 作为重跑许可
        code, text_out, text_err = self._invoke(["init", "--tasks", str(self.draft), "--request-id", req_id])
        self.assertEqual(code, 0)
        self.assertEqual(text_err, "")
        self.assertIn(rid, text_out)
        self.assertIn("已复用", text_out)
        self.assertNotIn(f"wb run {rid}", text_out)

        # WAITING_MANUAL 状态重试
        wait_runner = _MockRunner(["WAIT"])
        code, _, _ = self._invoke(["run", rid, "--json"], factory=wait_runner.factory)
        self.assertEqual(code, 3)
        code, out, _ = self._invoke(["init", "--tasks", str(self.draft), "--request-id", req_id, "--json"])
        self.assertEqual(code, 0)
        reused_wait = self._parse_json_line(out)
        self.assertTrue(reused_wait["data"]["reused"])
        self.assertEqual(reused_wait["data"]["run_id"], rid)
        self.assertEqual(reused_wait["data"]["status"], "WAITING_MANUAL")

        # PAUSED 状态重试
        fail_runner = _MockRunner([(1, "err")])
        code, _, _ = self._invoke(["run", rid, "--runner", "codex_cli", "--json"], factory=fail_runner.factory)
        self.assertEqual(code, 2)
        code, out, _ = self._invoke(["init", "--tasks", str(self.draft), "--request-id", req_id, "--json"])
        self.assertEqual(code, 0)
        reused_paused = self._parse_json_line(out)
        self.assertTrue(reused_paused["data"]["reused"])
        self.assertEqual(reused_paused["data"]["status"], "PAUSED")

        # DONE 终态重试：返回 DONE 且不重新加仓库锁
        pass_runner = _MockRunner([
            lambda: (self.put("a.txt", "done-v1"), impl_reply())[1],
            PASS_VERDICT,
        ])
        code, _, _ = self._invoke(["run", rid, "--json"], factory=pass_runner.factory)
        self.assertEqual(code, 0)
        lock_path = self.root / ".git" / "wb.lock"
        self.assertFalse(lock_path.exists())
        code, out, err = self._invoke(["init", "--tasks", str(self.draft), "--request-id", req_id, "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        reused_done = self._parse_json_line(out)
        self.assertTrue(reused_done["data"]["reused"])
        self.assertEqual(reused_done["data"]["run_id"], rid)
        self.assertEqual(reused_done["data"]["status"], "DONE")
        self.assertFalse(lock_path.exists())

        # ABORTED 终态重试
        self.git("checkout", "--", "a.txt")
        code, out, _ = self._invoke(["init", "--tasks", str(self.draft), "--request-id", "Req.Aborted", "--json"])
        self.assertEqual(code, 0)
        abort_rid = self._parse_json_line(out)["data"]["run_id"]
        self.assertEqual(self._invoke(["abort", abort_rid, "--reason", "测试中止"])[0], 0)
        code, out, _ = self._invoke(["init", "--tasks", str(self.draft), "--request-id", "Req.Aborted", "--json"])
        self.assertEqual(code, 0)
        reused_aborted = self._parse_json_line(out)
        self.assertTrue(reused_aborted["data"]["reused"])
        self.assertEqual(reused_aborted["data"]["run_id"], abort_rid)
        self.assertEqual(reused_aborted["data"]["status"], "ABORTED")

        # 冲突校验：1) allow_dirty 不同；2) 任务单原始字节不同；3) 项目注册工作区不同 -> 均返回 request_conflict 且原绑定不变
        code, out, err = self._invoke(
            ["init", "--tasks", str(self.draft), "--allow-dirty", "--request-id", req_id, "--json"]
        )
        self.assertEqual(code, 1)
        self.assertEqual(err, "")
        self.assertEqual(self._parse_json_line(out)["error"]["code"], "request_conflict")

        alt_draft = self.base / "alt_tasks.json"
        alt_draft.write_bytes(self.draft.read_bytes() + b"\n")
        code, out, err = self._invoke(["init", "--tasks", str(alt_draft), "--request-id", req_id, "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(err, "")
        self.assertEqual(self._parse_json_line(out)["error"]["code"], "request_conflict")

        alt_ws = self._create_project_repo("demo_alt")
        old_cfg = self.config.read_text(encoding="utf-8")
        try:
            self.config.write_text(old_cfg.replace(self.root.as_posix(), alt_ws.as_posix()), encoding="utf-8")
            code, out, err = self._invoke(["init", "--tasks", str(self.draft), "--request-id", req_id, "--json"])
            self.assertEqual(code, 1)
            self.assertEqual(err, "")
            self.assertEqual(self._parse_json_line(out)["error"]["code"], "request_conflict")
        finally:
            self.config.write_text(old_cfg, encoding="utf-8")
        self.assertEqual(binding_path.read_text(encoding="utf-8"), original_binding)

    def test_init_request_id_project_isolation(self):
        # 不同注册项目使用相同 request_id 互不冲突，各自独立绑定与复用
        self._create_project_repo("other")
        other_draft = self.base / "other_tasks.json"
        other_draft.write_text(json.dumps({
            "schema_version": "1",
            "project": "other",
            "title": "其他项目计划",
            "global_constraints": ["保持兼容"],
            "tasks": [
                {"id": "T1", "title": "任务一", "goal": "实现一", "allowed_files": ["a.txt"], "acceptance": ["验收一"]},
            ],
        }, ensure_ascii=False), encoding="utf-8")

        shared_req = "Shared-Req.01"
        c1, o1, _ = self._invoke(["init", "--tasks", str(self.draft), "--request-id", shared_req, "--json"])
        c2, o2, _ = self._invoke(["init", "--tasks", str(other_draft), "--request-id", shared_req, "--json"])
        self.assertEqual(c1, 0, o1)
        self.assertEqual(c2, 0, o2)
        d1 = self._parse_json_line(o1)["data"]
        d2 = self._parse_json_line(o2)["data"]
        self.assertFalse(d1["reused"])
        self.assertFalse(d2["reused"])
        self.assertEqual(d1["project"], "demo")
        self.assertEqual(d2["project"], "other")
        self.assertNotEqual(d1["run_id"], d2["run_id"])

        # 各自重试命中各自原运行
        rc1, ro1, _ = self._invoke(["init", "--tasks", str(self.draft), "--request-id", shared_req, "--json"])
        rc2, ro2, _ = self._invoke(["init", "--tasks", str(other_draft), "--request-id", shared_req, "--json"])
        self.assertEqual(rc1, 0)
        self.assertEqual(rc2, 0)
        self.assertTrue(self._parse_json_line(ro1)["data"]["reused"])
        self.assertEqual(self._parse_json_line(ro1)["data"]["run_id"], d1["run_id"])
        self.assertTrue(self._parse_json_line(ro2)["data"]["reused"])
        self.assertEqual(self._parse_json_line(ro2)["data"]["run_id"], d2["run_id"])

    def test_init_request_id_dirty_recovery_busy_and_legacy_status_stats_compat(self):
        # 1) 普通校验失败、脏目录、仓库被旧运行占用均不占用请求号；恢复后同请求号可首次初始化成功
        req_id = "Req-Recover-01"
        binding_path = self.home / "requests" / f"{request_key_hash('demo', req_id)}.json"

        bad_draft = self.base / "bad_req_tasks.json"
        bad_draft.write_text("{broken", encoding="utf-8")
        code, out, _ = self._invoke(["init", "--tasks", str(bad_draft), "--request-id", req_id, "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(self._parse_json_line(out)["error"]["code"], "invalid_tasks")
        self.assertFalse((self.home / "requests").exists())

        # 脏工作区失败 -> invalid_state，不发布绑定且不留仓库锁
        dirty_file = self.root / "untracked_dirty.txt"
        dirty_file.write_text("dirty", encoding="utf-8")
        code, out, _ = self._invoke(["init", "--tasks", str(self.draft), "--request-id", req_id, "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(self._parse_json_line(out)["error"]["code"], "invalid_state")
        self.assertFalse(binding_path.exists())
        self.assertFalse((self.root / ".git" / "wb.lock").exists())
        dirty_file.unlink()

        # 先建立一个无 request_id 的旧语义运行占用仓库锁
        code, out, _ = self._invoke(["init", "--tasks", str(self.draft), "--json"])
        self.assertEqual(code, 0)
        legacy_rid = self._parse_json_line(out)["data"]["run_id"]
        self.assertNotIn("request_id", json.loads((self.home / "runs" / legacy_rid / "state.json").read_text(encoding="utf-8")))

        # 仓库占用期间使用 req_id -> busy，且不占用请求号
        code, out, _ = self._invoke(["init", "--tasks", str(self.draft), "--request-id", req_id, "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(self._parse_json_line(out)["error"]["code"], "busy")
        self.assertFalse(binding_path.exists())

        # 中止旧运行释放锁后，同 req_id 首次初始化成功（reused=False）
        self.assertEqual(self._invoke(["abort", legacy_rid, "--reason", "测试中止"])[0], 0)
        code, out, err = self._invoke(["init", "--tasks", str(self.draft), "--request-id", req_id, "--json"])
        self.assertEqual(code, 0, out)
        self.assertEqual(err, "")
        recovered = self._parse_json_line(out)
        self.assertTrue(recovered["ok"])
        self.assertFalse(recovered["data"]["reused"])
        new_rid = recovered["data"]["run_id"]
        self.assertNotEqual(new_rid, legacy_rid)

        # 2) 旧 status 列表、单运行 status 与 stats 均与新旧状态兼容
        code, list_out, list_err = self._invoke(["status"])
        self.assertEqual(code, 0)
        self.assertEqual(list_err, "")
        self.assertIn(new_rid, list_out)
        self.assertNotIn(legacy_rid, list_out)

        code, stats_out, stats_err = self._invoke(["stats", "--project", "demo"])
        self.assertEqual(code, 0)
        self.assertEqual(stats_err, "")
        stats_data = json.loads(stats_out)
        self.assertEqual(len(stats_data), 1)
        self.assertEqual(stats_data[0]["status"], "ABORTED")
        self.assertEqual(stats_data[0]["runs"], 1)

    def test_init_request_id_unavailable_states_and_path_guards(self):
        req_id = "Req-Unavail-01"
        code, out, _ = self._invoke(["init", "--tasks", str(self.draft), "--request-id", req_id, "--json"])
        self.assertEqual(code, 0)
        rid = self._parse_json_line(out)["data"]["run_id"]
        run_dir = self.home / "runs" / rid
        state_path = run_dir / "state.json"
        lock_path = self.root / ".git" / "wb.lock"
        binding_path = self.home / "requests" / f"{request_key_hash('demo', req_id)}.json"
        orig_state_text = state_path.read_text(encoding="utf-8")
        orig_binding_text = binding_path.read_text(encoding="utf-8")
        runs_before = sorted(p.name for p in (self.home / "runs").iterdir())

        # 1) 状态损坏（非法状态值）-> request_unavailable，不新建运行且不清锁
        bad_state = json.loads(orig_state_text)
        bad_state["status"] = "BROKEN"
        state_path.write_text(json.dumps(bad_state, ensure_ascii=False), encoding="utf-8")
        code, out, err = self._invoke(["init", "--tasks", str(self.draft), "--request-id", req_id, "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(err, "")
        self.assertEqual(self._parse_json_line(out)["error"]["code"], "request_unavailable")
        self.assertTrue(lock_path.is_file())
        self.assertEqual(sorted(p.name for p in (self.home / "runs").iterdir()), runs_before)

        # 2) 身份冲突（state.tasks_sha256 与绑定不一致）-> request_unavailable，不清锁
        mismatch_state = json.loads(orig_state_text)
        mismatch_state["tasks_sha256"] = "0" * 64
        state_path.write_text(json.dumps(mismatch_state, ensure_ascii=False), encoding="utf-8")
        code, out, _ = self._invoke(["init", "--tasks", str(self.draft), "--request-id", req_id, "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(self._parse_json_line(out)["error"]["code"], "request_unavailable")
        self.assertTrue(lock_path.is_file())

        # 3) 状态文件缺失 -> request_unavailable，不重建且不清锁
        state_path.unlink()
        code, out, _ = self._invoke(["init", "--tasks", str(self.draft), "--request-id", req_id, "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(self._parse_json_line(out)["error"]["code"], "request_unavailable")
        self.assertTrue(lock_path.is_file())
        self.assertEqual(sorted(p.name for p in (self.home / "runs").iterdir()), runs_before)

        # 4) 绑定文件损坏 -> request_unavailable
        state_path.write_text(orig_state_text, encoding="utf-8")
        binding_path.write_text("{broken-binding", encoding="utf-8")
        code, out, _ = self._invoke(["init", "--tasks", str(self.draft), "--request-id", req_id, "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(self._parse_json_line(out)["error"]["code"], "request_unavailable")
        self.assertTrue(lock_path.is_file())

        # 5) 链接穿越保护：绑定路径或请求目录被识别为链接或非目录时均返回 request_unavailable
        binding_path.write_text(orig_binding_text, encoding="utf-8")
        with patch("src.engine.is_link", return_value=True):
            code, out, err = self._invoke(["init", "--tasks", str(self.draft), "--request-id", req_id, "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(err, "")
        self.assertEqual(self._parse_json_line(out)["error"]["code"], "request_unavailable")
        self.assertTrue(lock_path.is_file())

        self.assertEqual(self._invoke(["abort", rid, "--reason", "测试中止"])[0], 0)
        shutil.rmtree(self.home / "requests")
        (self.home / "requests").write_text("not-a-dir", encoding="utf-8")
        code, out, err = self._invoke(["init", "--tasks", str(self.draft), "--request-id", "Req-Blocked", "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(err, "")
        self.assertEqual(self._parse_json_line(out)["error"]["code"], "request_unavailable")
        (self.home / "requests").unlink()

        # 6) 中断窗口：原子发布绑定后 save_state 失败 -> request_unavailable 且按约定清理仓库锁
        with patch("src.engine.report.save_state", side_effect=OSError("SENSITIVE_DISK_ERR")):
            code, out, err = self._invoke(["init", "--tasks", str(self.draft), "--request-id", "Req-SaveFail", "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(err, "")
        res = self._parse_json_line(out)
        self.assertEqual(res["error"]["code"], "request_unavailable")
        self.assertNotIn("SENSITIVE_DISK_ERR", out)
        self.assertFalse(lock_path.exists())
        # 后续重试同请求号仍报 request_unavailable
        code, out, _ = self._invoke(["init", "--tasks", str(self.draft), "--request-id", "Req-SaveFail", "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(self._parse_json_line(out)["error"]["code"], "request_unavailable")

    def test_init_request_id_concurrent_lock_contention_and_race(self):
        script = (
            "import sys; from pathlib import Path; from src.cli import main; "
            "sys.exit(main(['init', '--tasks', sys.argv[1], '--request-id', sys.argv[2], '--json'], "
            "root=Path(sys.argv[3]), home=Path(sys.argv[4])))"
        )

        # 1) 真实按键锁竞争：父进程持有 request_lock 时，子进程同键 init 必须返回 busy 且不建新运行
        with request_lock(self.home, "demo", "Req-Contend"):
            proc = subprocess.run(
                [sys.executable, "-B", "-E", "-S", "-X", "utf8", "-c", script,
                 str(self.draft), "Req-Contend", str(self.engine), str(self.home)],
                cwd=str(ENGINE_ROOT), capture_output=True, text=True, encoding="utf-8",
            )
        self.assertEqual(proc.returncode, 1, repr(proc.stdout) + repr(proc.stderr))
        self.assertEqual(proc.stderr, "")
        res = self._parse_json_line(proc.stdout)
        self.assertEqual(res["error"]["code"], "busy")
        self.assertFalse((self.home / "runs").exists())

        # 2) 同键双进程并发竞争：绝不能成功建立两次，最终只存在单个运行
        procs = [
            subprocess.Popen(
                [sys.executable, "-B", "-E", "-S", "-X", "utf8", "-c", script,
                 str(self.draft), "Req-Race", str(self.engine), str(self.home)],
                cwd=str(ENGINE_ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf-8",
            )
            for _ in range(2)
        ]
        results = []
        for p in procs:
            out, err = p.communicate(timeout=30)
            self.assertEqual(err, "", repr(err))
            results.append((p.returncode, self._parse_json_line(out)))
        ok_results = [r for code, r in results if code == 0 and r["ok"]]
        err_results = [r for code, r in results if code != 0]
        self.assertGreaterEqual(len(ok_results), 1, results)
        for r in err_results:
            self.assertEqual(r["error"]["code"], "busy", results)
        created = [r for r in ok_results if not r["data"]["reused"]]
        self.assertEqual(len(created), 1, results)
        rids = {r["data"]["run_id"] for r in ok_results}
        self.assertEqual(len(rids), 1, results)
        state_files = list((self.home / "runs").glob("*/state.json"))
        self.assertEqual(len(state_files), 1)

    def test_init_request_id_abort_rollback_reusable_after_review_wait_and_blocked(self):
        # 正常在 REVIEW 人工等待或 REVIEW BLOCKED 后执行 abort --rollback，
        # closing=ABORTED 与 ABORTED 终态均须可复用原请求编号。
        from src import report as report_mod
        from src.engine import Engine

        self._write_tasks([
            {"id": "T1", "title": "任务一", "goal": "实现一", "allowed_files": ["a.txt"], "acceptance": ["验收一"]},
        ])

        # 1) REVIEW WAITING_MANUAL -> abort --rollback（校验 closing=ABORTED 与 ABORTED 两次落盘均可复用）
        req_wait = "Req-AbortRollbackWait-01"
        c, o, e = self._invoke(["init", "--tasks", str(self.draft), "--request-id", req_wait, "--json"])
        self.assertEqual(c, 0, o)
        self.assertEqual(e, "")
        rid_wait = self._parse_json_line(o)["data"]["run_id"]

        r_wait = _MockRunner([lambda: (self.put("a.txt", "wait-v1\n"), impl_reply())[1], "WAIT"])
        c, o, e = self._invoke(["run", rid_wait, "--json"], factory=r_wait.factory)
        self.assertEqual(c, 3, o)
        self.assertEqual(e, "")

        real_save_state = report_mod.save_state
        seen_closing = []

        def save_and_probe(folder, state):
            real_save_state(folder, state)
            probe = Engine(self.engine, None, home=self.home)
            reused = probe.init(self.draft, request_id=req_wait)
            self.assertTrue(probe.reused)
            self.assertEqual(reused["run_id"], rid_wait)
            seen_closing.append((state["status"], state.get("closing")))

        with patch("src.engine.report.save_state", side_effect=save_and_probe):
            c, o, e = self._invoke(["abort", rid_wait, "--rollback", "--reason", "回滚中止"])
        self.assertEqual(c, 0, e)
        self.assertIn(("WAITING_MANUAL", "ABORTED"), seen_closing)
        self.assertEqual(seen_closing[-1], ("ABORTED", None))

        c, o, e = self._invoke(["init", "--tasks", str(self.draft), "--request-id", req_wait, "--json"])
        self.assertEqual(c, 0, o)
        self.assertEqual(e, "")
        res = self._parse_json_line(o)
        self.assertTrue(res["ok"])
        self.assertTrue(res["data"]["reused"])
        self.assertEqual(res["data"]["run_id"], rid_wait)
        self.assertEqual(res["data"]["status"], "ABORTED")

        # 2) REVIEW BLOCKED -> abort --rollback -> 同号重试复用 ABORTED
        req_blocked = "Req-AbortRollbackBlocked-01"
        c, o, e = self._invoke(["init", "--tasks", str(self.draft), "--request-id", req_blocked, "--json"])
        self.assertEqual(c, 0, o)
        rid_blocked = self._parse_json_line(o)["data"]["run_id"]

        r_blocked = _MockRunner([
            lambda: (self.put("a.txt", "blocked-v1\n"), impl_reply())[1],
            review_reply("BLOCKED", "需人工核查", coverage="NONE"),
        ])
        c, o, e = self._invoke(["run", rid_blocked, "--json"], factory=r_blocked.factory)
        self.assertEqual(c, 2, o)
        self.assertEqual(self._invoke(["abort", rid_blocked, "--rollback", "--reason", "回滚中止"])[0], 0)

        c, o, e = self._invoke(["init", "--tasks", str(self.draft), "--request-id", req_blocked, "--json"])
        self.assertEqual(c, 0, o)
        self.assertEqual(e, "")
        res = self._parse_json_line(o)
        self.assertTrue(res["ok"])
        self.assertTrue(res["data"]["reused"])
        self.assertEqual(res["data"]["run_id"], rid_blocked)
        self.assertEqual(res["data"]["status"], "ABORTED")

    def test_result_command_cli_contract_and_errors(self):
        # wb result 默认输出 JSON，参数错误遵循同一信封和 invalid_arguments，--help 仍走正常帮助。
        for argv in (
            ["result"],
            ["result", "bad-id"],
            ["result", "../20260101-001"],
            ["result", "20260101-001", "--unknown"],
            ["result", "20260101-001", "--j"],
        ):
            with self.subTest(argv=argv):
                c, o, e = self._invoke(argv)
                self.assertEqual(c, 1, o)
                self.assertEqual(e, "")
                obj = self._parse_json_line(o)
                self.assertEqual(obj["version"], 1)
                self.assertFalse(obj["ok"])
                self.assertEqual(obj["command"], "result")
                self.assertIsNone(obj["data"])
                self.assertEqual(obj["error"]["code"], "invalid_arguments")

        # --help 保持正常帮助文本且退出码 0
        c, o, e = self._invoke(["result", "--help"])
        self.assertEqual(c, 0)
        self.assertIn("usage: wb result", o)

        # 不存在的合法编号报 not_found 且不创建目录
        self.assertFalse((self.home / "runs").exists())
        c, o, _ = self._invoke(["result", "20260101-999"])
        self.assertEqual(c, 1, o)
        obj = self._parse_json_line(o)
        self.assertEqual(obj["error"]["code"], "not_found")
        self.assertFalse((self.home / "runs").exists())

        # 初始化未完成与 ABORTED 报 result_not_ready；无声明 DONE 返回 result=null
        self._write_tasks([
            {"id": "T1", "title": "任务一", "goal": "实现一", "allowed_files": ["a.txt"], "acceptance": ["验收一"]},
        ])
        c, o, _ = self._invoke(["init", "--tasks", str(self.draft), "--json"])
        self.assertEqual(c, 0, o)
        rid = self._parse_json_line(o)["data"]["run_id"]
        for extra in ([], ["--json"]):
            c, o, _ = self._invoke(["result", rid, *extra])
            self.assertEqual(c, 1, o)
            obj = self._parse_json_line(o)
            self.assertEqual(obj["command"], "result")
            self.assertIsNone(obj["data"])
            self.assertEqual(obj["error"]["code"], "result_not_ready")

        runner = _MockRunner([
            lambda: (self.put("a.txt", "done\n"), impl_reply())[1],
            review_reply(summary="好"),
        ])
        c, o, _ = self._invoke(["run", rid, "--json"], factory=runner.factory)
        self.assertEqual(c, 0, o)
        c, o, _ = self._invoke(["result", rid])
        self.assertEqual(c, 0, o)
        obj = self._parse_json_line(o)
        self.assertTrue(obj["ok"])
        self.assertEqual(obj["command"], "result")
        self.assertIsNone(obj["error"])
        self.assertEqual(obj["data"]["run_id"], rid)
        self.assertEqual(obj["data"]["project"], "demo")
        self.assertEqual(obj["data"]["status"], "DONE")
        self.assertIsNone(obj["data"]["result"])
        self.assertEqual(len(obj["data"]["tasks"]), 1)
        self.assertRegex(obj["data"]["final_tree"], r"^[a-f0-9]{40}$")
