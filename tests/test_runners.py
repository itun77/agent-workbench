import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from src.config import load_config
from src.runners import ManualRunner, SubprocessRunner, parse_result

if __package__:
    from .test_engine import impl_reply, review_reply
else:
    from test_engine import impl_reply, review_reply


class ProcessTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.wb_home = self.base / "wb_home"
        self.workspace = self.base / "project"
        self.workspace.mkdir()
        self.output = self.base / "01_review.md"

    def call(self, code, mode="stdout", model="", timeout=10):
        script = self.base / "sample cli.py"
        script.write_text(code, encoding="utf-8")
        cmd = [sys.executable, str(script), "{model_args}", "{step_args}"]
        if mode == "final_file":
            cmd.append("{final_file}")
        runner = SubprocessRunner(dict(cmd=cmd, model_args=["-m", "{model}"], output_mode=mode,
                                      step_args={"review": ["--read"], "implement": ["--write"]}))
        return runner.run("测试\n" * 30000, self.workspace, self.output, model, timeout, "REVIEW")

    def test_decision_reply_sources(self):
        reply = impl_reply("NEED_DECISION", "final")
        for mode in ("stdout", "final_file", "agy"):
            with self.subTest(mode=mode):
                output = self.base / f"{mode}_impl.log"
                code = "import sys, pathlib; print('ACTION: NEED_DECISION\\nSUMMARY: log')"
                cfg = dict(output_mode="stdout", cmd=[sys.executable, "-c", code])
                if mode == "final_file":
                    cfg["output_mode"] = mode
                    cfg["cmd"][2] += f"; pathlib.Path(sys.argv[1]).write_text({reply!r}, encoding='utf-8')"
                    cfg["cmd"].append("{final_file}")
                elif mode == "agy":
                    cfg["protocol"] = mode
                    result = {"event": "result", "result": {"status": "SUCCESS", "response": reply}}
                    cfg["cmd"][2] = f"print({json.dumps(result)!r})"
                else:
                    cfg["cmd"][2] += f"; print({reply!r})"
                result = SubprocessRunner(cfg).run("实施", self.workspace, output, "", 10, "IMPLEMENT")
                self.assertEqual(result.status, "OK", result.error)
                self.assertEqual(parse_result(output.read_bytes(), "IMPLEMENT"),
                                 {"action": "NEED_DECISION", "summary": "final"})
        output = self.base / "01_impl.log"
        result = ManualRunner().run("实施", self.workspace, output, "", 10, "IMPLEMENT")
        self.assertIn(str(output), result.packet.read_text(encoding="utf-8"))
        self.assertFalse(output.exists())
        for text in (reply + "\n完成", "> " + reply, impl_reply(summary="  "), impl_reply("UNKNOWN"),
                     impl_reply(summary=None), reply.replace('"action":', '"action": "DONE", "action":')):
            with self.assertRaises(ValueError):
                parse_result(text.encode(), "IMPLEMENT")

    def test_risk_scope_escalation_only_in_verdict(self):
        marker = review_reply("REJECT", escalate="DESIGN_RISK")
        for quote in ("    " + marker.replace("\n", "\n    "), "> " + marker.replace("\n", "\n> "),
                      "~~~text\n" + marker + "\n~~~", "```text\n" + marker + "\n```",
                      '历史示例\n"escalate": "DESIGN_RISK"\n已修复'):
            with self.subTest(quote=quote):
                for reply, expected in ((review_reply(), "NONE"), (review_reply("REJECT"), "NONE"),
                                        (marker, "DESIGN_RISK")):
                    text = "\ufeff" + (quote + "\n" + reply).replace("\n", "\r\n")
                    self.assertEqual(parse_result(text.encode(), "REVIEW")["escalate"], expected)
        text = "\x1b[31m" + marker.replace("\n", "\r") + "\x1b[0m"
        self.assertEqual(parse_result(text.encode(), "REVIEW")["escalate"], "DESIGN_RISK")

    def test_decision_escalation_format(self):
        for coverage in ("FULL", "NONE"):
            reply = review_reply("REJECT", coverage=coverage, escalate="DESIGN_RISK")
            self.assertEqual(parse_result(reply.encode(), "REVIEW")["escalate"], "DESIGN_RISK")
        for reply in (review_reply(escalate="DESIGN_RISK"),
                      review_reply("BLOCKED", coverage="NONE", escalate="DESIGN_RISK"),
                      review_reply("REJECT", escalate="OTHER"), review_reply(evidence="REGRESSION"),
                      review_reply("REJECT", evidence="REGRESSION", escalate="DESIGN_RISK"),
                      review_reply("BLOCKED", coverage="NONE", evidence="OTHER"),
                      review_reply().replace('"escalate":', '"escalate": "NONE", "escalate":'),
                      review_reply().replace('"escalate":', '"extra": 1, "escalate":')):
            with self.assertRaises(ValueError):
                parse_result(reply.encode(), "REVIEW")

    def test_final_file_never_uses_stdout_as_evidence(self):
        result = self.call(f"""
import sys
from pathlib import Path
from unittest.mock import patch
print({review_reply(summary="ignored")!r})
assert sys.argv[1:4] == ['-m', 'x-1', '--read']
Path(sys.argv[4]).write_text({review_reply("REJECT", "wrong")!r}, encoding='utf-8')
""", "final_file", "x-1")
        self.assertEqual(result.status, "OK")
        self.assertEqual(parse_result(self.output.read_bytes(), "REVIEW")["verdict"], "REJECT")

    def test_missing_file_does_not_reuse_pass(self):
        result = self.call(f'print({review_reply(summary="ignored")!r})', "final_file")
        self.assertEqual(result.exit_code, 0)
        self.assertFalse(self.output.exists() and "PASS" in self.output.read_text())

    def test_stdout_stderr_stdin_and_omitted_model(self):
        result = self.call(f"""
import os,sys
assert 'GIT_INDEX_FILE' not in os.environ and sys.argv[1:] == ['--read']
assert sys.stdin.buffer.read().decode('utf-8') == '测试\\n'*30000
print({review_reply(summary="accepted")!r})
print({review_reply("REJECT", "ignored")!r}, file=sys.stderr)
""")
        self.assertEqual(result.status, "OK")
        self.assertEqual(parse_result(self.output.read_bytes(), "REVIEW")["verdict"], "PASS")
        self.assertIn("ignored", self.output.with_suffix(".stderr.log").read_text())

    def test_error_and_timeout(self):
        result = self.call("import sys; print('quota exceeded',file=sys.stderr);sys.exit(3)")
        self.assertEqual(result.status, "FAILED")
        self.assertIn("quota exceeded", result.error)
        self.output = self.base / "02_review.md"
        result = self.call("import time;time.sleep(20)", timeout=0.5)
        self.assertEqual(result.status, "FAILED")
        self.assertIn("timeout", result.error)

    @unittest.skipUnless(
        os.environ.get("WB_RUN_SLOW") == "1" and os.name == "nt" and shutil.which("codex"),
        "慢速真实 CLI 用例，需设 WB_RUN_SLOW=1 且在 Windows 上安装本机 Codex CLI",
    )
    def test_codex_exec_sandbox_permissions(self):
        """真实 CLI 执行临时仓库命令，模型端仅用本机回环服务，不需要登录。"""
        # 与其他临时仓库用例一致，隔离宿主 Git 配置和用户身份。
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("GIT_", "OPENAI_", "CODEX_API_", "AZURE_"))}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        subprocess.run(["git", "init", "-q"], cwd=self.workspace, env=env, check=True)
        witness = os.urandom(12).hex()
        (self.workspace / "witness.txt").write_text(witness, encoding="ascii")
        home = self.base / "home"
        home.mkdir()
        requests = []
        commands = []

        class LocalModel(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                requests.append(self.rfile.read(int(self.headers["Content-Length"])))
                n = len(requests)
                if n <= len(commands):
                    item = dict(type="function_call", name="exec_command", call_id=f"call_{n}",
                                arguments=json.dumps({"cmd": commands[n - 1]}))
                else:
                    item = dict(type="message", role="assistant", content=[
                        dict(type="output_text", text="probe finished", annotations=[])])
                item.update(id=f"item_{n}", status="completed")
                response = dict(id=f"resp_{n}", object="response", status="completed", output=[item])
                events = [
                    ("response.created", dict(response=dict(response, status="in_progress", output=[]))),
                    ("response.output_item.added", dict(item=item, output_index=0)),
                    ("response.output_item.done", dict(item=item, output_index=0)),
                    ("response.completed", dict(response=response)),
                ]
                payload = "".join(f"event: {name}\ndata: {json.dumps(dict(type=name, **args))}\n\n"
                                  for name, args in events).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        server = ThreadingHTTPServer(("127.0.0.1", 0), LocalModel)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        cfg = load_config(home=self.wb_home)["runners"]["codex_cli"]
        cmd = cfg["cmd"]
        pos = cmd.index("exec") + 1
        cmd[pos:pos] = [
            "--disable", "plugins", "--disable", "apps",
            "-c", "model_provider=wb_local", "-c", "model_providers.wb_local.name=Loopback",
            "-c", f"model_providers.wb_local.base_url=http://127.0.0.1:{server.server_port}/v1",
            "-c", "model_providers.wb_local.wire_api=responses",
        ]
        runner = SubprocessRunner(cfg)
        # 禁止临时用户目录触发后台插件拉取，测试请求只送往回环地址。
        env.update(CODEX_HOME=str(home), NO_PROXY="127.0.0.1", GIT_ALLOW_PROTOCOL="file",
                   HTTP_PROXY="http://127.0.0.1:1", HTTPS_PROXY="http://127.0.0.1:1")

        def run_step(step, sandbox, *actions):
            requests.clear()
            commands[:] = actions
            output = self.base / f"{step}.md"
            with patch.dict(os.environ, env, clear=True):
                result = runner.run("local probe", self.workspace, output, "gpt-5.4", 45, step)
            self.assertEqual(result.status, "OK", result.error)
            self.assertEqual(len(requests), len(actions) + 1)
            self.assertEqual(output.read_text(encoding="utf-8").strip(), "probe finished")
            log = output.with_suffix(".stderr.log").read_text(encoding="utf-8", errors="replace")
            self.assertIn("approval: never", log.splitlines()[:25])
            self.assertTrue(any(line.startswith("sandbox: " + sandbox) for line in log.splitlines()[:25]))

        write = "Set-Content -LiteralPath result.txt -Value written -ErrorAction Stop"
        run_step("REVIEW", "read-only", "Get-Content -LiteralPath witness.txt",
                 "git --no-optional-locks status --short", write)
        self.assertIn(witness.encode(), requests[1])
        self.assertIn(b"?? witness.txt", requests[2])
        self.assertFalse((self.workspace / "result.txt").exists())
        run_step("IMPLEMENT", "workspace-write", write)
        self.assertEqual((self.workspace / "result.txt").read_text().strip(), "written")

    def test_wb3_codex_model_only_from_header(self):
        from src.runners import codex_model
        path = self.base / "stderr.log"
        path.write_text("OpenAI Codex v1\n--------\nworkdir: x\nmodel: gpt-real\nprovider: openai\n"
                        "--------\nuser\nmodel: forged\n", encoding="utf8")
        self.assertEqual(codex_model(path), "gpt-real")
        path.write_text("user\nmodel: forged\n", encoding="utf8")
        self.assertIsNone(codex_model(path))

    def test_review_timeline_filters_out_implementation_content(self):
        from src.context import timeline
        logs = self.base / "01_impl.log"
        paths = ["tests/test_a.py", "app.py"]
        logs.with_suffix(".stderr.log").write_text(
            "diff --git a/tests/test_a.py b/tests/test_a.py\nprivate\nFAILED (failures=1)\n"
            "diff --git a/app.py b/app.py\nOK\n", encoding="utf8")
        steps = []
        for i, (tool, path, output) in enumerate([
                ("write_to_file", "tests/test_a.py", "private"),
                ("run_command", "", "private\nFAILED (failures=1)\n"),
                ("replace_file_content", "app.py", "private"),
                ("run_command", "", "OK\n")]):
            steps.append(json.dumps({"event": "step_update", "step_update": {
                "step_index": i, "state": "DONE", "tool_name": tool,
                "tool_info": {"parameters": {"TargetFile": (self.workspace / path).as_posix()},
                              "output": output}}}))
        logs.with_suffix(".stdout.log").write_text("\n".join(steps), encoding="utf8")
        for protocol in ["codex", "agy"]:
            record = timeline(logs, protocol, paths)
            self.assertNotIn("private", record)
            self.assertLess(record.index("tests/test_a.py"), record.index("FAILED (failures=1)"))
            self.assertLess(record.index("FAILED (failures=1)"), record.index("app.py"))
            self.assertLess(record.index("app.py"), record.index("OK"))

    def test_wb3_ag_stream_and_actual_model(self):
        program = self.base / "client.py"
        program.write_text("""
import sys,json
assert json.loads(sys.stdin.buffer.readline()) == {"event":"user","message":{"content":"hello\\nworld"}}
print(json.dumps({"event":"init","init":{"model":"gemini-4-neon-medium"}}))
print(json.dumps({"event":"result","result":{"status":"SUCCESS","response":"edited"}}))
""", encoding="utf8")
        cfg = load_config(home=self.wb_home)["runners"]["agy_cli"]
        cfg["cmd"] = [sys.executable, str(program), "{model_args}", "{step_args}"]
        result = SubprocessRunner(cfg).run("hello\nworld", self.workspace, self.output,
                                           "gemini-4-neon-medium", 10, "IMPLEMENT")
        self.assertEqual(result.status, "OK")
        self.assertEqual(result.actual_model, "gemini-4-neon-medium")
        self.assertEqual(self.output.read_text(encoding="utf8"), "edited")
        self.assertTrue(self.output.with_suffix(".stdout.log").exists())

    def test_agy_timeline_supports_edit_file_and_path_param(self):
        from src.context import timeline
        logs = self.base / "02_impl.log"
        test_path = (self.workspace / "tests/test_a.py").as_posix()
        app_path = (self.workspace / "app.py").as_posix().replace("/", "\\")
        steps = [
            json.dumps({"event": "step_update", "step_update": {
                "step_index": 0, "state": "DONE", "tool_name": "write_file",
                "tool_info": {"parameters": {"Path": test_path}}}}),
            json.dumps({"event": "step_update", "step_update": {
                "step_index": 1, "state": "DONE", "tool_name": "run_command",
                "tool_info": {"output": "FAILED (failures=1)\n"}}}),
            json.dumps({"event": "step_update", "step_update": {
                "step_index": 2, "state": "DONE", "tool_name": "edit_file",
                "tool_info": {"parameters": {"Path": app_path}}}}),
            json.dumps({"event": "step_update", "step_update": {
                "step_index": 3, "state": "DONE", "tool_name": "run_command",
                "tool_info": {"output": "OK\n"}}}),
        ]
        logs.with_suffix(".stdout.log").write_text("\n".join(steps), encoding="utf8")
        record = timeline(logs, "agy", ["tests/test_a.py", "app.py"])
        self.assertLess(record.index("tests/test_a.py"), record.index("FAILED (failures=1)"))
        self.assertLess(record.index("FAILED (failures=1)"), record.index("app.py"))
        self.assertLess(record.index("app.py"), record.index("OK"))

    def test_agy_review_injects_settings_and_audits_stream(self):
        program = self.base / "agy_review_client.py"
        captured = self.base / "captured_settings.json"
        events_file = self.base / "events.jsonl"
        program.write_text(f"""
import json, sys
from pathlib import Path
argv = sys.argv[1:]
assert "--sandbox" in argv, argv
idx = argv.index("--settings")
settings_path = Path(argv[idx + 1])
Path({str(captured)!r}).write_text(
    json.dumps({{"path": str(settings_path), "settings": json.loads(settings_path.read_text(encoding="utf-8"))}}),
    encoding="utf-8",
)
print(Path({str(events_file)!r}).read_text(encoding="utf-8"), end="")
""", encoding="utf8")
        cfg = load_config(home=self.wb_home)["runners"]["agy_cli"]
        cfg["cmd"] = [sys.executable, str(program), "{model_args}", "{step_args}"]
        runner = SubprocessRunner(cfg)

        def run_events(name, events, step="REVIEW"):
            events_file.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf8")
            out = self.base / f"{name}.md"
            return runner.run("review prompt", self.workspace, out, "gemini-4-neon-medium", 10, step), out

        init = {"event": "init", "init": {"model": "gemini-4-neon-medium"}}
        ok_result = {"event": "result", "result": {"status": "SUCCESS",
                                                   "response": review_reply(summary="clean")}}

        # 正常只读工具 + 明确被拒绝的 run_command(DENIED 或匹配 deny 规则的 ERROR) 应通过，且临时 settings 会自动清理
        res, out = run_events("clean", [
            init,
            {"event": "step_update", "step_update": {"state": "DONE", "tool_name": "read_file"}},
            {"event": "step_update", "step_update": {"state": "ACTIVE", "tool_name": "run_command"}},
            {"event": "step_update", "step_update": {"state": "DENIED", "tool_name": "run_command"}},
            {"event": "step_update", "step_update": {
                "state": "ERROR", "tool_name": "run_command",
                "tool_info": {"error": {"type": "TOOL_ERROR",
                                        "message": "permission check failed for command \"git status\": "
                                                   "Permission denied for command(git status). Matches user-configured deny rule."}},
            }},
            ok_result,
        ])
        self.assertEqual(res.status, "OK", res.error)
        self.assertEqual(parse_result(out.read_bytes(), "REVIEW")["verdict"], "PASS")
        meta = json.loads(captured.read_text(encoding="utf8"))
        self.assertFalse(Path(meta["path"]).exists())
        self.assertEqual(meta["settings"]["agentMode"], "")
        self.assertEqual(meta["settings"]["toolPermission"], "request-review")
        self.assertFalse(meta["settings"]["allowNonWorkspaceAccess"])
        for rule in ("write_file(*)", "command(*)", "mcp(*)"):
            self.assertIn(rule, meta["settings"]["permissions"]["deny"])

        # 尝试写入工具（即使 ERROR 被拒）、非只读工具 DONE、子代理、denied_actions 均判失败
        bad_cases = [
            ("write_attempt", [init, {"event": "step_update", "step_update": {
                "state": "ERROR", "tool_name": "edit_file"}}, ok_result], "写入工具"),
            ("cmd_done", [init, {"event": "step_update", "step_update": {
                "state": "DONE", "tool_name": "run_command"}}, ok_result], "非只读工具"),
            *[(f"cmd_{state.lower()}", [init, {"event": "step_update", "step_update": {
                "state": state, "tool_name": "run_command"}}, ok_result], "非只读工具")
              for state in ("ERROR", "FAILED", "CANCELLED")],
            ("cmd_deny_with_output", [init, {"event": "step_update", "step_update": {
                "state": "ERROR", "tool_name": "run_command",
                "tool_info": {"output": "ran", "error": {"type": "TOOL_ERROR", "message": "permission check failed for command \"x\": Matches user-configured deny rule."}},
            }}, ok_result], "非只读工具"),
            ("cmd_deny_text_in_message", [init, {"event": "step_update", "step_update": {
                "state": "ERROR", "tool_name": "run_command",
                "tool_info": {"error": {"type": "TOOL_ERROR", "message": "exit 1: Matches user-configured deny rule."}},
            }}, ok_result], "非只读工具"),
            ("subagent", [init, {"event": "step_update", "step_update": {
                "state": "DONE", "tool_name": "read_file", "subagent_info": {"id": "s1"}}}, ok_result], "子代理"),
            ("denied_actions", [init, {"event": "result", "result": {
                "status": "SUCCESS", "response": review_reply(summary="ok"),
                "denied_actions": [{"action": "command"}]}}], "被拒绝的动作"),
        ]
        for label, evs, expected in bad_cases:
            with self.subTest(label=label):
                res, out = run_events(label, evs)
                self.assertEqual(res.status, "FAILED")
                self.assertIn(expected, res.error)
                self.assertFalse(out.exists())

        # IMPLEMENT 侧若出现 denied_actions 也应报错，不静默放行半成品
        cfg_impl = load_config(home=self.wb_home)["runners"]["agy_cli"]
        impl_prog = self.base / "agy_impl_denied.py"
        impl_prog.write_text(
            'import json\n'
            'print(json.dumps({"event": "init", "init": {"model": "gemini-4-neon-medium"}}))\n'
            'print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "partial", '
            '"denied_actions": [{"action": "write_file"}]}}))\n',
            encoding="utf8",
        )
        cfg_impl["cmd"] = [sys.executable, str(impl_prog), "{model_args}", "{step_args}"]
        impl_res = SubprocessRunner(cfg_impl).run("impl", self.workspace, self.base / "impl_denied.log",
                                                  "gemini-4-neon-medium", 10, "IMPLEMENT")
        self.assertEqual(impl_res.status, "FAILED")
        self.assertIn("被拒绝的动作", impl_res.error)

    def test_prompt_limit_blocks_oversized_prompt_before_spawn(self):
        from src.runners import AGY_PROMPT_MAX_BYTES, prompt_limit

        self.assertEqual(prompt_limit({"protocol": "agy"}), AGY_PROMPT_MAX_BYTES)
        self.assertEqual(prompt_limit({"protocol": "agy", "prompt_max_bytes": 100}), 100)
        self.assertIsNone(prompt_limit({"protocol": "codex"}))
        self.assertIsNone(prompt_limit({"type": "manual"}))

        marker = self.base / "should_not_run"
        program = self.base / "probe.py"
        program.write_text(f"from pathlib import Path\nPath({str(marker)!r}).write_text('ran')\n", encoding="utf8")
        cfg = load_config(home=self.wb_home)["runners"]["agy_cli"]
        cfg["cmd"] = [sys.executable, str(program), "{model_args}", "{step_args}"]
        cfg["prompt_max_bytes"] = 16
        out = self.base / "too_big.md"
        res = SubprocessRunner(cfg).run("超出上限的提示词内容", self.workspace, out,
                                        "gemini-4-neon-medium", 10, "REVIEW")
        self.assertEqual(res.status, "FAILED")
        self.assertIn("超过上限 16 字节", res.error)
        self.assertFalse(marker.exists())
        self.assertFalse(out.exists())

    def test_agy_prompt_limit_counts_escaped_stream_json_and_boundary(self):
        marker = self.base / "spawned.flag"
        captured = self.base / "stdin_bytes.bin"
        program = self.base / "echo_agy.py"
        program.write_text(
            "import json, sys\n"
            "from pathlib import Path\n"
            f"Path({str(marker)!r}).write_text('ran', encoding='utf-8')\n"
            "raw = sys.stdin.buffer.read()\n"
            f"Path({str(captured)!r}).write_bytes(raw)\n"
            'print(json.dumps({"event": "init", "init": {"model": "gemini-4-neon-medium"}}))\n'
            'print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "ok"}}))\n',
            encoding="utf-8",
        )
        # 包含换行、引号、反斜杠与中文，确保 JSON 转义和封装开销大于原始 UTF-8 字节数
        text = '中文"引号"\\斜杠\n' * 10
        expected_wire = (json.dumps({"event": "user", "message": {"content": text}},
                                    ensure_ascii=False) + "\n").encode("utf-8")
        raw_len = len(text.encode("utf-8"))
        wire_len = len(expected_wire)
        self.assertGreater(wire_len, raw_len)

        cfg = load_config(home=self.wb_home)["runners"]["agy_cli"]
        cfg["cmd"] = [sys.executable, str(program), "{model_args}", "{step_args}"]

        # 上限位于原始 UTF-8 长度与最终 stream-json 长度之间（恰好少 1 字节）：必须拦截且不得启动子进程
        cfg["prompt_max_bytes"] = wire_len - 1
        out_over = self.base / "agy_over.md"
        res_over = SubprocessRunner(cfg).run(text, self.workspace, out_over,
                                             "gemini-4-neon-medium", 10, "IMPLEMENT")
        self.assertEqual(res_over.status, "FAILED")
        self.assertIn(f"{wire_len} 字节超过上限 {wire_len - 1} 字节", res_over.error)
        self.assertFalse(marker.exists())
        self.assertFalse(out_over.exists())

        # 上限恰好等于最终 stream-json 字节数：允许启动且 stdin 仅封装一次
        cfg["prompt_max_bytes"] = wire_len
        out_exact = self.base / "agy_exact.md"
        res_exact = SubprocessRunner(cfg).run(text, self.workspace, out_exact,
                                              "gemini-4-neon-medium", 10, "IMPLEMENT")
        self.assertEqual(res_exact.status, "OK", res_exact.error)
        self.assertTrue(marker.exists())
        self.assertEqual(captured.read_bytes(), expected_wire)
        self.assertEqual(json.loads(captured.read_bytes().decode("utf-8"))["message"]["content"], text)

        # 其他协议维持原始 UTF-8 字节口径：等于原始长度允许，少 1 字节拦截
        marker_codex = self.base / "codex_spawned.flag"
        codex_prog = self.base / "echo_codex.py"
        codex_prog.write_text(
            "import sys\n"
            "from pathlib import Path\n"
            f"Path({str(marker_codex)!r}).write_text('ran', encoding='utf-8')\n"
            "data = sys.stdin.buffer.read()\n"
            "Path(sys.argv[1]).write_bytes(data)\n",
            encoding="utf-8",
        )
        codex_cfg = dict(
            protocol="codex", type="subprocess",
            cmd=[sys.executable, str(codex_prog), "{final_file}"],
            model_args=[], output_mode="final_file",
            step_args={"implement": [], "review": []},
            prompt_max_bytes=raw_len,
        )
        out_codex_ok = self.base / "codex_exact.md"
        res_codex_ok = SubprocessRunner(codex_cfg).run(text, self.workspace, out_codex_ok,
                                                       "", 10, "IMPLEMENT")
        self.assertEqual(res_codex_ok.status, "OK", res_codex_ok.error)
        self.assertEqual(out_codex_ok.read_bytes(), text.encode("utf-8"))

        marker_codex.unlink()
        codex_cfg["prompt_max_bytes"] = raw_len - 1
        out_codex_over = self.base / "codex_over.md"
        res_codex_over = SubprocessRunner(codex_cfg).run(text, self.workspace, out_codex_over,
                                                         "", 10, "IMPLEMENT")
        self.assertEqual(res_codex_over.status, "FAILED")
        self.assertIn(f"{raw_len} 字节超过上限 {raw_len - 1} 字节", res_codex_over.error)
        self.assertFalse(marker_codex.exists())

    def test_verdict_coverage_and_regression(self):
        for verdict, coverage, evidence in (("PASS", "FULL", "NONE"), ("REJECT", "FULL", "NONE"),
                                            ("BLOCKED", "NONE", "REGRESSION")):
            text = "正文\n" + review_reply(verdict, "核对结果", coverage=coverage, evidence=evidence)
            result = parse_result(text.encode(), "REVIEW")
            self.assertEqual((result["verdict"], result["coverage"], result["evidence"], result["summary"]),
                             (verdict, coverage, evidence, "核对结果"))
        with self.assertRaises(ValueError):
            parse_result(review_reply().replace("</WB_RESULT>", "说明\n</WB_RESULT>").encode(), "REVIEW")
