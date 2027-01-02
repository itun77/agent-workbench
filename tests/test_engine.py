import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.config import ENGINE_ROOT
from src.engine import Engine, RequestConflict, RequestUnavailable
from src.lock import Busy, RepoLock, file_lock, request_key_hash, request_lock
from src.report import statistics
from src.runners import RunResult

if __package__:
    from .test_git_ops import GitFixture
else:
    from test_git_ops import GitFixture


def result_block(**fields):
    return "<WB_RESULT>\n" + json.dumps(fields, ensure_ascii=False) + "\n</WB_RESULT>"


def review_reply(verdict="PASS", summary="已独立核对", *, coverage="FULL", escalate="NONE", evidence="NONE"):
    return result_block(verdict=verdict, coverage=coverage, escalate=escalate, evidence=evidence, summary=summary)


def impl_reply(action="DONE", summary="已实施"):
    return result_block(action=action, summary=summary)


PASS = review_reply()
REQUEST_CONTROL = review_reply("BLOCKED", "需要对照", coverage="NONE", evidence="REGRESSION")
REJECT = "具体问题\n" + review_reply("REJECT", "需要改动", coverage="NONE")


def check_evidence_order(case, r2_impl, r2_review):
    case.assertLess(r2_impl.index("变更统计"), r2_impl.index("当前差异"))
    case.assertLess(r2_impl.index("上次独立审查"), r2_impl.index("当前差异"))

    patch_pos = r2_review.index("当前差异")
    for heading in ("变更统计", "已验证快照", "测试 [", "上次独立审查"):
        case.assertLess(r2_review.index(heading), patch_pos, heading)
    # 完整 diff 正文出现在“当前差异”之后
    case.assertGreater(r2_review.index("diff --git a/a.txt b/a.txt"), patch_pos)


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
            if step == "IMPLEMENT" and "<WB_RESULT>" not in text:
                text += "\n" + impl_reply()
        output_file.write_text(text, encoding="utf-8")
        return RunResult("FAILED" if code else "OK", code, output_file, 0.1)


def passing_suite(argv, workspace, timeout, log):
    """仅供不考察进程行为的审查测试使用，意外命令必须暴露。"""
    outputs = {"print('OK')": "OK", "print('FULL')": "FULL"}
    if len(argv) != 3 or list(argv[:2]) != [sys.executable, "-c"] or argv[2] not in outputs:
        raise AssertionError(f"不应替代该命令 {argv!r}")
    if not workspace.is_dir() or timeout <= 0:
        raise AssertionError("测试工作区或超时设置无效")
    with log.open("xb") as stream:
        stream.write((json.dumps(argv, ensure_ascii=False) + "\n").encode())
        stream.write((outputs[argv[2]] + os.linesep).encode())
        stream.write(b"\nexit=0 elapsed=0.000s\n")
    return 0, 0.0


class SuiteContractTests(unittest.TestCase):
    def test_passing_suite_matches_real_log(self):
        from src.engine import run_test

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for label in ("OK", "FULL"):
                with self.subTest(label=label):
                    argv = [sys.executable, "-c", f"print('{label}')"]
                    actual, fake = root / (label + ".log"), root / (label + ".stub")
                    code, duration = run_test(argv, root, 10, actual)
                    self.assertEqual(code, 0)
                    self.assertGreaterEqual(duration, 0)
                    self.assertEqual(passing_suite(argv, root, 10, fake), (0, 0.0))
                    normalized = re.sub(rb"elapsed=\d+\.\d{3}s\n\Z", b"elapsed=0.000s\n", actual.read_bytes())
                    self.assertEqual(fake.read_bytes(), normalized)
            with self.assertRaises(AssertionError):
                passing_suite([sys.executable, "-c", "raise SystemExit(1)"], root, 10, root / "bad.log")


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

    @patch("src.engine.run_test", passing_suite)
    def test_json_receipt_truncated_implementation_example(self):
        self.init()
        example = "历史示例\n~~~json\n" + impl_reply()
        self.fake.actions = [self.change("edit", reply=(0, example)), "WAIT"]
        state = self.execute()
        self.assertEqual(state["pause_reason"], "runner_failed")
        self.assertEqual([e["step"] for e in state["tasks"]["T1"]["history"]], ["IMPLEMENT"])

    @patch("src.engine.run_test", passing_suite)
    def test_json_receipt_truncated_review_example(self):
        self.init()
        example = "历史示例\n```text\n" + PASS
        self.fake.actions = [self.change("edit"), example,
                             example + "\n````\n" + review_reply(summary="正式裁决")]
        self.assertEqual(self.execute()["pause_reason"], "verdict_parse_failed")
        done = self.execute(from_step="review")
        self.assertEqual(done["status"], "DONE")
        self.assertEqual(done["tasks"]["T1"]["review_summary"], "正式裁决")

    @patch("src.engine.run_test", passing_suite)
    def test_json_receipt_pass_and_old_review_rejected(self):
        self.init()
        self.fake.actions = [self.change("a", reply=impl_reply()), "VERDICT: PASS\nSUMMARY: old"]
        self.assertEqual(self.execute()["pause_reason"], "verdict_parse_failed")
        self.fake.actions = [review_reply(coverage="NONE"), review_reply()]
        blocked = self.execute(from_step="review")
        self.assertEqual(blocked["pause_reason"], "review_blocked")
        self.assertIn("FULL", blocked["pause_detail"])
        self.assertEqual(self.execute(from_step="review")["status"], "DONE")

    def test_json_receipt_invalid_implementation_never_tests(self):
        self.init()
        for value, raw in (("a", "ACTION: NEED_DECISION\nSUMMARY: old"), ("b", ""),
                           ("c", impl_reply() + "\n" + impl_reply()), ("d", review_reply())):
            self.fake.actions = [self.change(value, reply=(0, raw)), "WAIT"]
            s = self.execute()
            self.assertEqual(s["pause_reason"], "runner_failed")
            self.assertFalse(any(e["step"] == "TEST" for e in s["tasks"]["T1"]["history"]))

    def test_json_receipt_invalid_manual_request_on_switch(self):
        self.init()
        self.fake.actions = ["WAIT", "WAIT"]
        state = self.execute(runner="gui_manual")
        receipt = self.folder / state["manual_pending"]["output"]
        receipt.write_text("<WB_RESULT>\n{}", encoding="utf-8")
        self.assertEqual(self.execute(runner="codex_cli")["pause_reason"], "runner_failed")
        self.assertEqual(len(self.calls), 1)

    @patch("src.engine.run_test", passing_suite)
    def test_json_receipt_design_risk_with_blank_lines(self):
        self.init()
        reply = review_reply("REJECT", "设计冲突", escalate="DESIGN_RISK").replace(", ", ",\n\n")
        self.fake.actions = [self.change("a", reply=impl_reply()), reply, "WAIT"]
        state = self.execute()
        self.assertEqual(state["pause_reason"], "need_decision")
        self.assertEqual(len(self.calls), 2)


    @patch("src.engine.run_test", passing_suite)
    def test_shared_context_implement_after_blocked(self):
        self.init()
        self.fake.actions = [self.change("a"), "入口未校验\n" + REJECT, self.change("b"),
                             review_reply("BLOCKED", "缺少异常测试", coverage="NONE"), self.change("c"), PASS]
        self.assertEqual(self.execute()["pause_reason"], "review_blocked")
        self.assertEqual(self.execute(from_step="implement")["status"], "DONE")
        for _, _, _, prompt in self.calls[-2:]:
            self.assertEqual(prompt.count("入口未校验"), 1)
            self.assertEqual(prompt.count("缺少异常测试"), 1)

    @patch("src.engine.run_test", passing_suite)
    def test_shared_context_actual_blocked_reason(self):
        self.init()
        bad = review_reply("PASS", "错误的通过结论", coverage="NONE")
        self.fake.actions = [self.change("a"), REJECT, self.change("b"), bad, bad, self.change("c"), PASS]
        paused = self.execute()
        self.assertEqual(paused["pause_reason"], "review_blocked")
        self.assertEqual(self.execute(from_step="review")["pause_reason"], "review_blocked")
        self.assertEqual(self.execute(from_step="implement")["status"], "DONE")
        for _, _, _, prompt in self.calls[-3:]:
            self.assertNotIn("错误的通过结论", prompt)
            self.assertIn(paused["pause_detail"], prompt)
            self.assertEqual(prompt.count("具体问题"), 1)
        self.assertEqual(paused["tasks"]["T1"]["history"][-1]["summary"], paused["pause_detail"])

    @patch("src.engine.run_test", passing_suite)
    def test_shared_context_first_invalid_pass(self):
        self.init()
        bad = review_reply("PASS", "不可信的通过摘要", coverage="NONE")
        self.fake.actions = [self.change("a"), bad, self.change("b"), PASS]
        paused = self.execute()
        self.assertEqual(paused["pause_reason"], "review_blocked")
        self.assertEqual(self.execute(from_step="implement")["status"], "DONE")
        for _, _, _, prompt in self.calls[-2:]:
            self.assertIn(paused["pause_detail"], prompt)
            self.assertNotIn("不可信的通过摘要", prompt)

    def test_decision_request_before_no_changes(self):
        from src.cli import commands

        self.init(self.task, dict(self.task, id="T2"))
        self.fake.actions = ["方案有冲突\n" + impl_reply("NEED_DECISION", "数据如何隔离？")]
        s = self.execute()
        self.assertEqual(s["pause_reason"], "need_decision")
        self.assertIn("数据如何隔离", s["pause_detail"])
        self.assertIn('--from implement --reason', commands(s)[0])
        self.assertEqual(self.execute()["status"], "PAUSED")
        for options in (dict(from_step="implement"), dict(from_step="implement", reason=" "),
                        dict(from_step="test"), dict(from_step="review"), dict(action="approve", reason="跳过")):
            with self.assertRaises(ValueError):
                self.execute(**options)
        self.fake.actions = [self.change("v1"), PASS, self.change("v2"), PASS]
        s = self.execute(from_step="implement", reason="复用现有隔离模块")
        self.assertEqual(s["status"], "DONE")
        self.assertEqual(s["tasks"]["T1"]["round"], 1)
        self.assertIn("复用现有隔离模块", self.calls[1][-1])
        self.assertTrue(all("need_decision" not in item["execution_errors"]
                            for item in statistics(self.home, "demo")[0]["implementation"]))
        self.assertIn("复用现有隔离模块", self.calls[2][-1])
        for call in self.calls[3:]:
            self.assertNotIn("复用现有隔离模块", call[-1])

    def test_decision_followup_keeps_design_after_size_confirmation(self):
        self.configure(test="assert open('a.txt').read() == 'fixed'", limit=400000)
        self.init()
        self.fake.actions = [impl_reply("NEED_DECISION", "是否扩展结构？"),
                             self.change("x" * 201000), self.change("fixed"), PASS]
        self.assertEqual(self.execute()["pause_reason"], "need_decision")
        s = self.execute(from_step="implement", reason="保留原结构")
        self.assertEqual((s["current_step"], s["pause_reason"]), ("TEST", "need_decision"))
        s = self.execute(from_step="implement", reason="接受当前规模")
        self.assertEqual(s["status"], "DONE")
        for prompt in (self.calls[2][-1], self.calls[-1][-1]):
            for text in ("是否扩展结构？", "保留原结构", "接受当前规模"):
                self.assertEqual(prompt.count(text), 1, text)
            self.assertLess(prompt.index("保留原结构"), prompt.index("接受当前规模"))

    def test_decision_followup_manual_request_precedes_switch(self):
        self.init()
        self.fake.actions = ["WAIT", "WAIT"]
        s = self.execute(runner="gui_manual")
        self.put("a.txt", "partial")
        receipt = self.folder / s["manual_pending"]["output"]
        receipt.write_text(impl_reply("NEED_DECISION", "是否继续？"), encoding="utf-8")
        s = self.execute(runner="codex_cli")
        self.assertEqual((s["pause_reason"], s["pause_detail"]), ("need_decision", "是否继续？"))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual([e["step"] for e in s["tasks"]["T1"]["history"]], ["IMPLEMENT"])
        self.fake.actions = [self.change("fixed"), PASS]
        s = self.execute(from_step="implement", reason="按原方案继续")
        self.assertEqual(s["status"], "DONE")
        self.assertEqual(self.calls[1][1], "codex_cli")
        self.assertIn("按原方案继续", self.calls[1][-1])

    def test_decision_followup_long_final_request(self):
        self.init()
        summary = "核实边界" * 2000 + "后再决定"
        reply = "实施记录\n" + impl_reply("NEED_DECISION", summary) + "\n\n"
        self.fake.actions = [self.change("partial", reply=reply), PASS]
        s = self.execute()
        self.assertEqual((s["current_step"], s["pause_reason"]), ("IMPLEMENT", "need_decision"))
        self.assertEqual(s["pause_detail"], summary)
        self.assertEqual([e["step"] for e in s["tasks"]["T1"]["history"]], ["IMPLEMENT"])

    def test_decision_manual_partial_and_scope(self):
        self.init()
        self.fake.actions = ["WAIT"]
        s = self.execute(runner="gui_manual")
        self.put("other.txt", "partial")
        reply = impl_reply("NEED_DECISION", "核对边界")
        (self.folder / s["manual_pending"]["output"]).write_text(reply, encoding="utf-8")
        self.assertEqual(self.execute()["pause_reason"], "scope_violation")
        s = self.execute(allow_scope_override=True, reason="只允许额外文件")
        self.assertEqual(s["pause_reason"], "need_decision")
        self.assertEqual([e["step"] for e in s["tasks"]["T1"]["history"] if e["step"] == "TEST"], [])
        self.assertEqual((self.root / "other.txt").read_text(), "partial")
        self.fake.actions = [self.change("done", "third.txt")]
        s = self.execute(from_step="implement", reason="继续实施")
        self.assertEqual(s["pause_reason"], "scope_violation")

    def test_decision_design_risk_preserves_review(self):
        body = "".join(f"line_{i}\n" for i in range(80))
        self.init()
        self.fake.actions = [
            self.change(body), review_reply("REJECT", "入口 A"),
            self.change(body.replace("line_1\n", "fixed\n")),
            "入口 B 仍有相同缺陷\n" + review_reply("REJECT", "共同原因", escalate="DESIGN_RISK"),
            "WAIT",
        ]
        s = self.execute()
        self.assertEqual(s["pause_reason"], "need_decision")
        self.assertIn("共同原因", s["pause_detail"])
        self.assertEqual(len(self.calls), 4)
        self.fake.actions = [self.change(body.replace("line_2\n", "also fixed\n")), PASS]
        s = self.execute(from_step="implement", reason="两个入口都复用原规则")
        self.assertEqual(s["status"], "DONE")
        self.assertIn("两个入口都复用原规则", self.calls[4][-1])
        self.assertIn("两个入口都复用原规则", self.calls[5][-1])
        self.assertIn("入口 A", self.calls[5][-1])
        self.assertEqual(self.calls[5][-1].count("共同原因"), 2)  # 人工请求和最近一份驳回原文
        reviews = [e for e in s["tasks"]["T1"]["history"] if e["step"] == "REVIEW"]
        self.assertEqual([e["review_mode"] for e in reviews], ["full", "incremental", "incremental"])
        self.assertGreater(reviews[1]["cumulative_diff_bytes"], reviews[1]["diff_bytes"])
        self.assertEqual(reviews[2]["review_base_seq"], reviews[1]["seq"])

    def test_decision_conflicting_pass(self):
        self.init()
        self.fake.actions = [self.change("ok", reply="ACTION: NEED_DECISION\nSUMMARY: 示例\n完成\n" + impl_reply()),
                             review_reply(escalate="DESIGN_RISK")]
        self.assertEqual(self.execute()["pause_reason"], "review_blocked")

    def test_decision_large_test_failure(self):
        self.configure(test="assert open('a.txt').read().startswith('ok')", limit=400000)
        self.init()
        self.fake.actions = [self.change("x" * 201000), "WAIT"]
        s = self.execute()
        self.assertEqual(s["pause_reason"], "need_decision")
        self.assertEqual(s["current_step"], "TEST")
        self.assertEqual(len(self.calls), 1)
        self.fake.actions = [self.change("y" * 201000), self.change("ok"), PASS]
        s = self.execute(from_step="implement", reason="继续按原方案返工")
        self.assertEqual(s["status"], "DONE")
        self.assertEqual(s["tasks"]["T1"]["round"], 3)
        self.assertIn("上次失败日志", self.calls[1][-1])

    def test_decision_large_folded_review(self):
        self.configure(limit=10000)
        self.init(dict(self.task, allowed_files=["a.txt", "values.json"]))
        def edit():
            self.put("values.json", json.dumps(["v" * 205000]))
            self.put("a.txt", "v1")
            self.put("auto.lock", "g" * 50000)
            return "完成"
        self.fake.actions = [edit, REJECT, "WAIT"]
        s = self.execute()
        self.assertEqual(s["pause_reason"], "need_decision")
        review = s["tasks"]["T1"]["history"][-1]
        self.assertLess(review["diff_bytes"], 10000)
        self.assertLess(review["code_diff_bytes"], 1000)
        self.assertGreater(review["data_diff_bytes"], 205000)
        self.assertEqual(review["cumulative_diff_bytes"], review["code_diff_bytes"] + review["data_diff_bytes"])
        self.fake.actions = [self.change("v2"), PASS]
        self.assertEqual(self.execute(from_step="implement", reason="按原方案继续")["status"], "DONE")

    def test_decision_rollback_gate_cannot_bypass(self):
        self.init()
        self.fake.actions = [self.change("partial", reply=impl_reply("NEED_DECISION", "如何继续")), "WAIT"]
        self.assertEqual(self.execute()["pause_reason"], "need_decision")
        self.git("add", "a.txt")
        self.assertEqual(self.execute("rollback")["pause_reason"], "index_changed")
        self.git("restore", "--staged", "a.txt")
        self.assertEqual(self.execute()["pause_reason"], "need_decision")
        self.assertEqual(len(self.calls), 1)
        self.execute(from_step="implement", reason="沿用现有结构")
        self.assertIn("如何继续", self.calls[-1][-1])
        self.assertIn("沿用现有结构", self.calls[-1][-1])
        self.execute("rollback")
        self.fake.actions = [self.change("fixed"), PASS]
        self.assertEqual(self.execute()["status"], "DONE")
        self.assertNotIn("沿用现有结构", self.calls[-2][-1])

    def test_decision_new_risk_after_size_confirmation_and_budget(self):
        self.configure(budget=1, limit=400000)
        self.init()
        risk = review_reply("REJECT", "设计存在冲突", coverage="NONE", escalate="DESIGN_RISK")
        self.fake.actions = [self.change("x" * 201000), REJECT,
                             self.change("y" * 201000), risk, self.change("small"), REJECT]
        self.assertEqual(self.execute()["pause_reason"], "need_decision")
        s = self.execute(from_step="implement", reason="接受当前规模")
        self.assertEqual(s["pause_reason"], "need_decision")
        self.assertIn("设计存在冲突", s["pause_detail"])
        s = self.execute(from_step="implement", reason="仍按原方案")
        self.assertEqual(s["pause_reason"], "max_revisions")
        self.assertEqual(s["tasks"]["T1"]["round"], 3)

    def test_decision_large_pass_and_internal_levels(self):
        self.configure(limit=400000)
        self.init()
        self.fake.actions = [self.change("x" * 101000), REJECT, self.change("y" * 151000), REJECT,
                             self.change("z" * 230000), PASS]
        s = self.execute()
        self.assertEqual(s["status"], "DONE")
        reviews = [e for e in s["tasks"]["T1"]["history"] if e["step"] == "REVIEW"]
        self.assertEqual([e["size_level"] for e in reviews], ["notice", "warning", "high"])
        self.assertLess(reviews[-1]["cumulative_diff_bytes"], 231000)

    def test_risk_scope_growth_from_last_confirmation(self):
        self.configure(test="raise SystemExit(1)", budget=5, limit=500000)
        self.init()
        self.fake.actions = [self.change("x" * n) for n in (215000, 245000, 314999, 315000, 415000)] + ["WAIT"]
        first = self.execute()
        self.assertEqual(first["pause_reason"], "need_decision")
        start = first["tasks"]["T1"]["history"][-1]["cumulative_diff_bytes"]
        second = self.execute(from_step="implement", reason="接受当前规模", runner="codex_cli")
        self.assertEqual(second["pause_reason"], "need_decision")
        t = second["tasks"]["T1"]
        self.assertEqual(t["confirmed_size_bytes"], start)
        sizes = [e["cumulative_diff_bytes"] for e in t["history"] if e["step"] == "TEST"]
        self.assertEqual(sizes, [start, start + 30000, start + 99999, start + 100000])
        third = self.execute(from_step="implement", reason="确认新增规模")
        self.assertEqual(third["pause_reason"], "need_decision")
        self.assertEqual(third["tasks"]["T1"]["confirmed_size_bytes"], start + 100000)
        self.assertEqual(len(self.calls), 5)

    @patch("src.engine.run_test", passing_suite)
    def test_risk_scope_design_does_not_extend_size(self):
        self.configure(budget=4, limit=500000)
        self.init()
        risk = review_reply("REJECT", "入口规则不一致", coverage="NONE", escalate="DESIGN_RISK")
        self.fake.actions = [self.change("x" * 215000), REJECT, self.change("x" * 280000), risk,
                             self.change("x" * 315000), risk, self.change("x" * 330000), PASS]
        first = self.execute()
        start = first["tasks"]["T1"]["history"][-1]["cumulative_diff_bytes"]
        design = self.execute(from_step="implement", reason="接受当前规模")
        self.assertIn("入口规则不一致", design["pause_detail"])
        self.assertNotIn("累计差异", design["pause_detail"])
        both = self.execute(from_step="implement", reason="沿用原设计")
        self.assertIn("入口规则不一致", both["pause_detail"])
        self.assertIn("累计差异", both["pause_detail"])
        self.assertEqual(both["tasks"]["T1"]["confirmed_size_bytes"], start)
        done = self.execute(from_step="implement", reason="确认设计及规模")
        self.assertEqual(done["status"], "DONE")
        self.assertEqual(done["tasks"]["T1"]["confirmed_size_bytes"], start + 100000)

    @patch("src.engine.run_test", passing_suite)
    def test_risk_scope_drop_and_rollback(self):
        self.configure(budget=4, limit=400000)
        self.init()
        self.fake.actions = [self.change("x" * 210000), REJECT, self.change("small"), REJECT,
                             self.change("y" * 211000), REJECT]
        self.assertEqual(self.execute()["pause_reason"], "need_decision")
        again = self.execute(from_step="implement", reason="第一次确认")
        self.assertEqual(again["pause_reason"], "need_decision")
        self.assertNotIn("confirmed_size_bytes", again["tasks"]["T1"])
        self.fake.actions = ["WAIT"]
        waiting = self.execute(from_step="implement", reason="第二次确认")
        self.assertIn("confirmed_size_bytes", waiting["tasks"]["T1"])
        self.assertNotIn("confirmed_size_bytes", self.execute("rollback")["tasks"]["T1"])

    @patch("src.engine.run_test", passing_suite)
    def test_risk_scope_full_review_keeps_latest_rejection(self):
        self.init()
        blocked = "内部补证细节\n" + review_reply("BLOCKED", "缺少用例记录", coverage="NONE")
        self.fake.actions = [self.change("a"), "已解决项\n" + REJECT,
                             self.change("b"), "入口遗漏项\n" + REJECT,
                             self.change("c"), blocked, blocked, PASS]
        self.assertEqual(self.execute()["pause_reason"], "review_blocked")
        self.assertEqual(self.execute(from_step="review")["pause_reason"], "review_blocked")
        done = self.execute(from_step="review")
        self.assertEqual(done["status"], "DONE")
        for call in self.calls[-2:]:
            prompt = call[-1]
            self.assertEqual(prompt.count("入口遗漏项"), 1)
            self.assertEqual(prompt.count("缺少用例记录"), 1)
            self.assertNotIn("已解决项", prompt)
            self.assertNotIn("内部补证细节", prompt)
        reviews = [e for e in done["tasks"]["T1"]["history"] if e["step"] == "REVIEW"]
        self.assertTrue(all(e["review_mode"] == "full" for e in reviews))

    @patch("src.engine.run_test", passing_suite)
    def test_risk_scope_full_review_after_bad_receipt(self):
        self.init()
        self.fake.actions = [self.change("a"), "首轮有效问题\n" + REJECT, self.change("b"),
                             "错误格式回执", PASS]
        self.assertEqual(self.execute()["pause_reason"], "verdict_parse_failed")
        self.assertEqual(self.execute(from_step="review")["status"], "DONE")
        self.assertEqual(self.calls[-1][-1].count("首轮有效问题"), 1)
        self.assertNotIn("错误格式回执", self.calls[-1][-1])

    @patch("src.engine.run_test", passing_suite)
    def test_risk_scope_unverified_rejection_after_blocked(self):
        self.init()
        self.fake.actions = [self.change("a"), REJECT, self.change("b"),
                             review_reply("BLOCKED", "需补证", coverage="NONE"), PASS]
        state = self.execute()
        rejection = next(e for e in state["tasks"]["T1"]["history"] if e["verdict"] == "REJECT")
        receipt = self.folder / rejection["output"]
        receipt.write_text("伪造内容\n" + REJECT, encoding="utf-8")
        self.assertEqual(self.execute(from_step="review")["pause_reason"], "review_blocked")
        receipt.unlink()
        self.assertEqual(self.execute(from_step="review")["pause_reason"], "review_blocked")
        self.assertEqual(len(self.calls), 4)

    @patch("src.engine.run_test", passing_suite)
    def test_partial_rejection_removed_while_waiting_for_review(self):
        self.init()
        self.fake.actions = [self.change("first"), REJECT, self.change("fixed"), "WAIT"]
        waiting = self.execute()
        task = waiting["tasks"]["T1"]
        receipt = self.folder / task["last_review"]
        original = receipt.read_bytes()
        receipt.unlink()
        (self.folder / waiting["manual_pending"]["output"]).write_text(PASS, encoding="utf-8")

        paused = self.execute()
        self.assertEqual(paused["pause_reason"], "review_blocked")
        self.assertIn("回执缺失", paused["pause_detail"])
        self.assertIsNone(paused["tasks"]["T1"]["done_tree"])
        receipt.write_bytes(original)
        self.fake.actions = [PASS]
        done = self.execute(from_step="review")
        self.assertEqual(done["status"], "DONE")
        reviews = [e for e in done["tasks"]["T1"]["history"] if e["step"] == "REVIEW"]
        self.assertTrue(all(e["review_mode"] == "full" for e in reviews))

    @patch("src.engine.run_test", passing_suite)
    def test_partial_rejection_changed_during_implementation(self):
        self.init()

        def edit():
            task = json.loads(self.state_path.read_bytes())["tasks"]["T1"]
            (self.folder / task["last_review"]).write_text("改写\n" + REJECT, encoding="utf-8")
            self.put("a.txt", "fixed")
            return impl_reply()

        self.fake.actions = [self.change("first"), REJECT, edit]
        paused = self.execute()
        self.assertEqual(paused["pause_reason"], "review_blocked")
        self.assertIn("校验摘要不符", paused["pause_detail"])
        self.assertEqual(sum(e["step"] == "TEST" for e in paused["tasks"]["T1"]["history"]), 1)

    @patch("src.engine.run_test", passing_suite)
    def test_risk_scope_quoted_full_verdict(self):
        self.init()
        example = "历史示例\n```text\n" + review_reply("REJECT", "曾有冲突", escalate="DESIGN_RISK") + "\n```\n"
        self.fake.actions = [self.change("ok"), example + PASS]
        self.assertEqual(self.execute()["status"], "DONE")

    def test_risk_scope_quoted_escalation_allows_control(self):
        self.prepare_regression(required=False)
        self.fake.actions = [self.write_fix, "历史记录\n    \"escalate\": \"DESIGN_RISK\"\n" + REQUEST_CONTROL, PASS]
        state = self.execute(profile="codex")
        self.assertEqual(state["status"], "DONE")
        self.assertIn("回归对照", self.calls[-1][-1])

    def test_decision_size_levels(self):
        from src.engine import size_level

        for size, expected in [(99999, "normal"), (100000, "notice"), (149999, "notice"),
                               (150000, "warning"), (199999, "warning"), (200000, "high")]:
            self.assertEqual(size_level(size), expected)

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
        with self.assertRaises(ValueError):
            self.execute("abort")
        with self.assertRaises(ValueError):
            self.execute("abort", reason="   ")
        aborted = self.execute("abort", reason="确认结束当前运行")
        self.assertEqual(aborted["status"], "ABORTED")
        self.assertEqual(aborted["abort_reason"], "确认结束当前运行")
        self.assertIn("中止原因：确认结束当前运行", (self.folder / "summary.md").read_text(encoding="utf-8"))
        row = json.loads(self.history.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(row["abort_reason"], "确认结束当前运行")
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
        self.fake.actions = [self.change("v1"), review_reply("BLOCKED", "需要确认", coverage="NONE")]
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
        aborted = self.execute("abort", rollback=True, reason="测试不稳定，回滚中止")
        self.assertEqual(aborted["status"], "ABORTED")
        self.assertEqual(aborted["abort_reason"], "测试不稳定，回滚中止")
        self.assertIn("中止原因：测试不稳定，回滚中止", (self.folder / "summary.md").read_text(encoding="utf-8"))
        row = json.loads(self.history.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(row["abort_reason"], "测试不稳定，回滚中止")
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
        self.assertEqual(self.execute("abort", reason="暂存区异常中止")["status"], "ABORTED")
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
        self.fake.actions = [review_reply("BLOCKED", "需要审批", coverage="NONE")]
        s = self.execute(from_step="review")
        self.assertEqual(s["pause_reason"], "review_blocked")
        self.assertTrue((self.folder / "T1/04_test_unit.log").exists())
        self.assertTrue((self.folder / "T1/03_review.md").exists())
        self.assertEqual(self.execute("approve", reason="已核验")["current_step"], "FINAL")
        self.assertEqual(self.execute()["status"], "DONE")

    @patch("src.engine.run_test", passing_suite)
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
            self.execute("abort", reason="中断前中止原因")
        self.assertTrue(self.lock.exists())
        recovered = self.execute()
        self.assertEqual(recovered["status"], "ABORTED")
        self.assertEqual(recovered["abort_reason"], "中断前中止原因")
        self.assertIn("中止原因：中断前中止原因", (self.folder / "summary.md").read_text(encoding="utf-8"))
        rows = [json.loads(line) for line in self.history.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["abort_reason"], "中断前中止原因")
        self.assertFalse(self.lock.exists())

    def test_abort_rejects_invalid_utf8_before_rollback(self):
        self.init()
        path = self.put("a.txt", "待保留的修改")
        state_before = self.state_path.read_bytes()
        with self.assertRaises(ValueError) as error:
            self.execute("abort", rollback=True, reason="无效原因\udcff")
        self.assertEqual(path.read_text(encoding="utf-8"), "待保留的修改")
        self.assertEqual(self.state_path.read_bytes(), state_before)
        self.assertTrue(self.lock.exists())
        self.assertFalse(self.history.exists())
        self.assertIn("UTF-8", str(error.exception))

        aborted = self.execute("abort", rollback=True, reason="确认回滚")
        self.assertEqual(aborted["status"], "ABORTED")
        self.assertEqual(path.read_bytes(), b"base\n")
        self.assertFalse(self.lock.exists())

    def test_rollback_failure_holds_lock(self):
        self.init()
        self.fake.actions = ["WAIT"]
        self.execute()
        (self.root / "a.txt").unlink()
        self.put("a.txt/x.local", "protected")
        s = self.execute("abort", rollback=True, reason="首次尝试回滚中止")
        self.assertEqual(s["pause_reason"], "rollback_incomplete")
        self.assertNotIn("abort_reason", s)
        self.assertTrue(self.lock.exists())
        self.assertEqual(self.execute()["status"], "PAUSED")
        self.assertEqual(self.execute("abort", reason="保留现场直接中止")["status"], "ABORTED")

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
        self.execute("abort", reason="核验总结不含已废弃修复任务")
        self.assertNotIn("## R1 ", (self.folder / "summary.md").read_text(encoding="utf-8"))

    def test_unconfigured_live_run_stays_ready(self):
        self.init()
        with self.assertRaisesRegex(ValueError, "Runner"):
            Engine(self.engine, home=self.home).execute(self.rid)
        self.assertEqual(json.loads(self.state_path.read_bytes())["status"], "READY")

    def test_cli_exit_codes_and_no_duplicate_on_completion(self):
        from contextlib import redirect_stderr, redirect_stdout
        from io import StringIO
        from src.cli import main
        self.init()
        self.fake.actions = ["WAIT"]
        def invoke(*args):
            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                return main(list(args), root=self.engine, home=self.home, factory=self.fake.factory)

        self.assertEqual(invoke("run", self.rid), 3)
        self.assertEqual(invoke("status", self.rid), 0)
        self.assertEqual(invoke("run", self.rid), 2)
        self.assertEqual(invoke("abort", self.rid), 1)
        self.assertEqual(invoke("abort", self.rid, "--reason", "CLI 退出码测试中止"), 0)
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
        blocked = review_reply("BLOCKED", "缺少失败记录", coverage="NONE", evidence="REGRESSION")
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

    def test_control_failure_reason_reaches_both_roles(self):
        self.prepare_regression(required=False)

        def weak_test():
            self.put("a.txt", "changed")
            self.put("tests/test_app.py", "assert True\n")
            return impl_reply()

        self.fake.actions = [self._initial_broken_value, REJECT, weak_test, REQUEST_CONTROL,
                             self.write_fix, review_reply("BLOCKED", "缺少其他证据", coverage="NONE"), PASS]
        paused = self.execute(profile="codex")
        self.assertEqual(paused["pause_reason"], "review_blocked")
        detail = paused["pause_detail"]
        self.assertIn("旧代码未复现明确的断言失败", detail)
        blocked = self.execute(from_step="implement")
        self.assertEqual(blocked["pause_detail"], "缺少其他证据")
        for _, _, _, prompt in self.calls[-2:]:
            self.assertEqual(prompt.count(detail), 1)
            self.assertIn("具体问题", prompt)
            self.assertNotIn("需要对照", prompt)
        self.assertEqual(paused["tasks"]["T1"]["history"][-1]["summary"], detail)
        self.assertEqual(self.execute(from_step="review")["status"], "DONE")
        self.assertIn("缺少其他证据", self.calls[-1][-1])
        self.assertNotIn(detail, self.calls[-1][-1])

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
        self.execute("abort", reason="测试新运行不沿用旧 profile")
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
                    output_file.write_text(impl_reply(), encoding="utf-8")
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

        blocked = review_reply("BLOCKED", "尚缺回归对照证据", coverage="NONE", evidence="REGRESSION")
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

    @patch("src.engine.run_test", passing_suite)
    def test_prompt_max_bytes_blocks_review_and_degrades_implement(self):
        # 1) REVIEW：diff 本身未超过 project.diff_max_bytes，但最终 prompt 超过 runner prompt_max_bytes 时应拦截
        (self.home / "config.local.toml").write_text(
            '[roles.review]\nrunner = "agy_cli"\nmodel = "gemini-4-neon-medium"\n'
            '[runners.agy_cli]\nprompt_max_bytes = 2500\n',
            encoding="utf-8",
        )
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

    @patch("src.engine.run_test", passing_suite)
    def test_prompt_max_bytes_degrades_implement_then_blocks_if_still_over(self):
        # IMPLEMENT 超限时先降级为 diff --stat 重建并放行；若降级后仍超限则阻断
        (self.home / "config.local.toml").write_text(
            '[roles.implement]\nrunner = "agy_cli"\nmodel = "gemini-4-neon-medium"\n'
            '[runners.agy_cli]\nprompt_max_bytes = 2500\n',
            encoding="utf-8",
        )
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

    def _first_existing_fix(self):
        self.put("a.txt", "fixed_v1")
        self.put("tests/test_app.py",
                 "from pathlib import Path\nassert Path('a.txt').read_text().startswith('fixed'), 'not fixed'\n")
        return "r1"

    def _second_existing_fix(self):
        self.put("a.txt", "fixed_v2")
        return "r2"

    def test_existing_impl_prefers_task_start(self):
        # 未声明 regression_tests 但修改了已有文件 a.txt：即使经历 R1 REJECT，R2 动态补测仍优先用 tree_pre
        self.prepare_regression(required=False)

        self.fake.actions = [self._first_existing_fix, REJECT, self._second_existing_fix, REQUEST_CONTROL, PASS]
        s = self.execute(profile="codex")
        self.assertEqual(s["status"], "DONE")
        control = s["tasks"]["T1"]["evidence"][0]["control"]
        self.assertEqual(control["base"], s["tasks"]["T1"]["tree_pre"])
        self.assertEqual(control["base_kind"], "task_start")
        self.assertIsNone(control["base_review_seq"])

    def test_explicit_regression_prefers_task_start(self):
        # 显式声明 regression_tests 时，即使 R2 也严格用 tree_pre
        self.prepare_regression(required=True)
        self.fake.actions = [self._first_existing_fix, REJECT, self._second_existing_fix, PASS]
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

    def _initial_broken_value(self):
        self.put("tests/test_app.py", "from pathlib import Path\nassert '=' in Path('a.txt').read_text()\n")
        self.put("a.txt", "value=broken")
        return "initial"

    def test_explicit_regression_does_not_fall_back(self):
        def fix_index_error():
            self.put("a.txt", "value=fixed")
            self.put("tests/test_app.py", "from pathlib import Path\n"
                     "value = Path('a.txt').read_text().split('=')[1]\n"
                     "assert value == 'fixed', 'wrong value'\n")
            return "fix"

        # 显式声明 regression_tests：起点退出码 1 且 INCONCLUSIVE，有驳回后实现变更也不回退
        self.prepare_regression(required=True)
        self.fake.actions = [self._initial_broken_value, REJECT, fix_index_error]
        s1 = self.execute(profile="codex")
        self.assertEqual(s1["status"], "PAUSED")
        self.assertEqual(s1["pause_reason"], "review_blocked")
        c1 = s1["tasks"]["T1"]["history"][-1]["tests"][0]["control"]
        self.assertEqual(c1["base_kind"], "task_start")
        self.assertEqual(c1["outcome"], "INCONCLUSIVE")
        self.assertEqual(list((self.folder / "T1").glob("*_reject_control.log")), [])

    def test_passing_control_does_not_fall_back(self):
        # 起点退出码为 0（NOT_REPRODUCED）：即使有驳回后实现变更也不回退
        def fix_pass_on_start():
            self.put("a.txt", "value=fixed")
            self.put("tests/test_app.py", "assert True\n")
            return "fix"

        self.prepare_regression(required=False)
        self.fake.actions = [self._initial_broken_value, REJECT, fix_pass_on_start, REQUEST_CONTROL]
        s2 = self.execute(profile="codex")
        self.assertEqual(s2["status"], "PAUSED")
        c2 = s2["tasks"]["T1"]["history"][-1]["tests"][0]["control"]
        self.assertEqual(c2["base_kind"], "task_start")
        self.assertEqual(c2["code"], 0)
        self.assertEqual(c2["outcome"], "NOT_REPRODUCED")
        self.assertEqual(list((self.folder / "T1").glob("*_reject_control.log")), [])

    def test_exit_two_control_does_not_fall_back(self):
        # 起点退出码为 2（非 1）：不回退
        def fix_exit_two_on_start():
            self.put("a.txt", "value=fixed")
            self.put("tests/test_app.py", "import sys\nfrom pathlib import Path\n"
                     "text = Path('a.txt').read_text()\n"
                     "if '=' not in text: sys.exit(2)\n"
                     "assert text == 'value=fixed', 'wrong value'\n")
            return "fix"

        self.prepare_regression(required=False)
        self.fake.actions = [self._initial_broken_value, REJECT, fix_exit_two_on_start, REQUEST_CONTROL]
        s3 = self.execute(profile="codex")
        self.assertEqual(s3["status"], "PAUSED")
        c3 = s3["tasks"]["T1"]["history"][-1]["tests"][0]["control"]
        self.assertEqual(c3["base_kind"], "task_start")
        self.assertEqual(c3["code"], 2)
        self.assertEqual(c3["outcome"], "INCONCLUSIVE")
        self.assertEqual(list((self.folder / "T1").glob("*_reject_control.log")), [])

    def test_test_only_change_does_not_fall_back(self):
        # 上次驳回后仅修改测试和生成文件（无实现变更）：不回退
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

        pause = review_reply("BLOCKED", "暂停", coverage="NONE")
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

    def test_missing_rejected_tree_blocks_control(self):
        # 旧驳回快照对象已不存在时明确报错，不得静默改用 tree_pre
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

    def test_rollback_discards_rejected_history(self):
        # 回滚后历史仍含回滚前 REJECT，不得跨 ROLLBACK 复用旧快照
        self.prepare_new_module()
        self.fake.actions = [self.write_app, REJECT, "WAIT"]
        s_rej = self.execute(profile="codex")
        self.assertEqual(s_rej["tasks"]["T1"]["round"], 2)
        self.execute("rollback")
        # 回滚后重新实施首轮并收到 evidence 为 REGRESSION：应视作无有效驳回快照而跳过自动补测
        self.fake.actions = [self.write_app, REQUEST_CONTROL]
        s_after = self.execute()
        self.assertEqual(s_after["pause_reason"], "review_blocked")
        self.assertIn("无可对照旧实现基准", s_after["pause_detail"])
        self.assertIsNotNone(s_after["tasks"]["T1"]["tested_tree"])
        self.assertIsNone(s_after["tasks"]["T1"].get("retry_base_tree"))

    def test_rollback_to_start_discards_rejected_history(self):
        # T1 曾被驳回并完成后进入 T2，再执行 rollback --to-start：重启 T1 不得复用旧驳回快照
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

    def _configure_discovery(self):
        discover = (
            "import pathlib, runpy, sys; sys.dont_write_bytecode = True; "
            "[runpy.run_path(str(p)) for p in sorted(pathlib.Path('tests').glob('test_*.py'))]"
        )
        self.configure(test=discover)

    def test_previous_reject_control_syncs_reverted_test(self):
        self._configure_discovery()
        # 已有测试首轮被改写、次轮恢复至任务起点原状，对照副本不得残留首轮旧断言
        base_existing = "from pathlib import Path\nassert Path('a.txt').exists()\n"
        self.put("tests/test_existing.py", base_existing)
        self.commit()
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

    def test_previous_reject_control_syncs_renamed_fixture(self):
        self._configure_discovery()
        # 测试夹具数据文件改名，对照副本须同步删除旧夹具并复制新夹具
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
                     # 残留夹具是对照环境错误，若用 assert，引擎会把它当成成功复现的回归。
                     "if Path('tests/data_old.txt').exists():\n"
                     "    raise RuntimeError('stale fixture: tests/data_old.txt')\n"
                     "assert Path('tests/data_new.txt').exists(), 'missing fixture'\n"
                     "assert Path('tests/data_new.txt').read_text().strip() == 'ok'\n"
                     "assert app.VALUE in (0, 1)\n")
            return "r2"

        self.fake.actions = [r1_with_fixture, REJECT, r2_rename_fixture, REQUEST_CONTROL]
        s_b = self.execute(profile="codex")
        self.assertEqual(s_b["pause_reason"], "review_blocked")
        control_b = s_b["tasks"]["T1"]["history"][-1]["tests"][0]["control"]
        self.assertEqual(control_b["base_kind"], "previous_reject")
        control_log = (self.folder / control_b["log"]).read_text(encoding="utf-8", errors="replace")
        self.assertEqual(control_b["outcome"], "NOT_REPRODUCED", control_log)
        self.assertEqual(control_b["files"], ["tests/test_app.py"])
        self.assertEqual(control_b["synced_files"], ["tests/test_app.py", "tests/data_new.txt"])
        self.assertEqual(control_b["removed_files"], ["tests/data_old.txt"])
        persisted = json.loads(self.state_path.read_bytes())
        persisted_ctrl = persisted["tasks"]["T1"]["history"][-1]["tests"][0]["control"]
        self.assertEqual(persisted_ctrl["synced_files"], ["tests/test_app.py", "tests/data_new.txt"])
        self.assertEqual(persisted_ctrl["removed_files"], ["tests/data_old.txt"])

    @patch("src.engine.run_test", passing_suite)
    def test_c3_mixed_rename_threshold(self):
        self.configure(limit=4096)
        self.init(self.task, dict(self.task, id="T2", allowed_files=["a.txt", "a.json", "b.json"]))
        def rename():
            (self.root / "a.txt").rename(self.root / "a.json")
            self.put("b.json", json.dumps("b" * 8192))
            return "done"
        self.fake.actions = [self.change(json.dumps("a" * 49152)), PASS,
                             rename, PASS]
        s = self.execute()
        self.assertEqual(s["pause_reason"], "diff_too_large")
        self.assertEqual(s["status"], "PAUSED")
        self.assertEqual(s["current_task_index"], 1)
        self.assertEqual(s["tasks"]["T1"]["status"], "DONE")
        self.assertEqual(s["current_step"], "REVIEW")
        self.assertEqual([call[0] for call in self.calls], ["IMPLEMENT", "REVIEW", "IMPLEMENT"])
        self.assertFalse((self.root / "a.txt").exists())
        self.assertEqual((self.root / "a.json").read_text(), json.dumps("a" * 49152))
        self.assertEqual((self.root / "b.json").read_text(), json.dumps("b" * 8192))

    def test_c3_manual_packet_damage(self):
        from src.runners import ManualRunner
        self.configure(limit=4096)
        self.init()
        self.fake.actions = [self.change("source\n" * 6000)]
        runners = iter([self.fake.factory("gui_manual", {}), ManualRunner()])
        state = Engine(self.engine, lambda *args: next(runners), home=self.home).execute(self.rid)
        self.assertEqual(state["status"], "WAITING_MANUAL")
        pending = state["manual_pending"]
        packet = Path(pending["packet"])
        packet.write_bytes(packet.read_bytes()[:-30])
        (self.folder / pending["output"]).write_text(PASS, encoding="utf-8")
        self.assertEqual(self.execute()["pause_reason"], "review_blocked")

    def test_c3_manual_multiple_files(self):
        self.configure(limit=4096)
        self.init(dict(self.task, allowed_files=["a.txt", "b.py"]))
        def edit():
            self.put("a.txt", "first\n" * 3000)
            self.put("b.py", "second\n" * 3000)
            return "done"
        from src.runners import ManualRunner
        self.fake.actions = [edit]
        runners = iter([self.fake.factory("gui_manual", {}), ManualRunner()])
        state = Engine(self.engine, lambda *args: next(runners), home=self.home).execute(self.rid)
        self.assertEqual(state["status"], "WAITING_MANUAL")
        packet = Path(state["manual_pending"]["packet"]).read_text(encoding="utf-8")
        prompt = packet.split("---\n\n", 1)[1]
        self.assertIn('--literal-pathspecs', prompt)
        self.assertIn('"a.txt" L1-', prompt)
        self.assertIn('"b.py" L', prompt)
        event = state["tasks"]["T1"]["history"][-1]
        self.assertLessEqual(event["diff_bytes"], 4096)
        self.assertEqual(event["prompt_bytes"], len(prompt.encode()))

        output = self.folder / event["output"]
        output.with_suffix(".patch").write_bytes(b"damaged")
        output.write_text(PASS, encoding="utf-8")
        result = self.execute()
        self.assertEqual(result["pause_reason"], "review_blocked")
        self.assertIn("补丁", result["pause_detail"])
        approved = self.execute("approve", reason="已核验")
        self.assertEqual(approved["pause_reason"], "review_blocked")
        self.assertNotEqual(approved["tasks"]["T1"]["status"], "DONE")

    @patch("src.engine.run_test", passing_suite)
    def test_c3_prompt_budget_after_manifest(self):
        (self.home / "config.local.toml").write_text(
            '[roles.review]\nrunner = "agy_cli"\nmodel = "demo"\n'
            '[runners.agy_cli]\nprompt_max_bytes = 500\n', encoding="utf-8")
        self.init()
        self.fake.actions = [self.change("large\n" * 7000)]
        result = self.execute()
        self.assertEqual(result["pause_reason"], "diff_too_large")
        self.assertIn("按需清单", result["pause_detail"])
        self.assertEqual(len(self.calls), 1)

    @patch("src.engine.run_test", passing_suite)
    def test_c3_folded_and_legacy_summary(self):
        from src import report
        self.configure(limit=4096)
        self.init(dict(self.task, allowed_files=["a.txt", "big.json"]))
        def edit():
            self.put("a.txt", "source\n" * 6000)
            self.put("big.json", json.dumps(["data" * 100] * 100))
            self.put("auto.lock", "generated\n" * 6000)
            return "done"
        self.fake.actions = [edit, PASS]
        state = self.execute()
        self.assertEqual(state["status"], "DONE")
        event = next(e for e in state["tasks"]["T1"]["history"] if e["step"] == "REVIEW")
        self.assertEqual(event["folded_files"][0]["path"], "big.json")
        patch = (self.folder / event["output"]).with_suffix(".patch").read_bytes()
        self.assertEqual(patch.count(b"+source"), 6000)
        self.assertNotIn(b"+generated", patch)
        self.assertNotIn(b"diff --git a/big.json", patch)
        self.assertIn("on_demand", report.summary(state, "DONE"))
        for key in ("delivery_mode", "diff_bytes", "prompt_bytes"):
            event.pop(key)
        self.assertNotIn("on_demand", report.summary(state, "DONE"))

    @patch("src.engine.run_test", passing_suite)
    def test_c3_manifest_over_limit(self):
        self.configure(limit=100)
        self.init()
        self.fake.actions = [self.change("large\n" * 7000)]
        self.assertEqual(self.execute()["pause_reason"], "diff_too_large")
        self.assertEqual(len(self.calls), 1)

    def test_c3_agy_round_and_cumulative(self):
        (self.home / "config.local.toml").write_text(
            '[roles.review]\nrunner = "agy_cli"\nmodel = "demo"\n', encoding="utf-8")
        self.configure(limit=4096)
        self.init(dict(self.task, allowed_files=["a.txt", "b.py"]))
        original = self.fake.run
        def inspect(prompt, workdir, *args):
            if "按需审查" in prompt:
                directory, = workdir.glob(".wb_review_materials*")
                cumulative = (directory / "cumulative_diff.patch").read_bytes()
                self.assertIn(b"first", cumulative)
                if "增量复审说明" in prompt:
                    self.assertIn("round_diff.patch", prompt)
                    delta = (directory / "round_diff.patch").read_bytes()
                    self.assertNotIn(b"first", delta)
                    self.assertEqual(delta.count(b"+second"), 6000)
            return original(prompt, workdir, *args)
        self.fake.run = inspect
        self.fake.actions = [self.change("first\n" * 7000), review_reply("REJECT", "修正"),
                             self.change("second\n" * 6000, "b.py"), PASS]
        state = self.execute()
        self.assertEqual(state["status"], "DONE")
        self.assertIn("round_diff.patch", self.calls[-1][3])

    @patch("src.engine.run_test", passing_suite)
    def test_c3_large_review_requires_coverage(self):
        (self.home / "config.local.toml").write_text(
            '[roles.review]\nrunner = "codex_cli"\nmodel = "demo"\n', encoding="utf-8")
        self.configure(limit=4096)
        self.init()
        self.fake.actions = [self.change("line of code\n" * 4000), review_reply(coverage="NONE")]
        state = self.execute()
        self.assertEqual(state["pause_reason"], "review_blocked")
        self.assertIn("按需审查", self.calls[-1][3])
        self.assertNotIn("line of code", self.calls[-1][3])

    @patch("src.engine.run_test", passing_suite)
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

    @patch("src.engine.run_test", passing_suite)
    def test_review_exact_limit_does_not_fold(self):
        big_payload = json.dumps({"rows": ["v" * 100 for _ in range(360)]}, indent=2) + "\n"
        task = dict(self.task, allowed_files=["exact.json"])
        start = self.snapshots()
        self.put("exact.json", big_payload)
        exact_tree = self.snap.snapshot()
        exact_diff_len = len(self.snap.patch(start, exact_tree, ["auto.lock"])[0])
        (self.root / "exact.json").unlink()

        # 差异字节数恰好等于 diff_max_bytes 时不应折叠
        self.configure(limit=exact_diff_len)
        self.init(task)
        self.fake.actions = [self.change(big_payload, "exact.json"), PASS]
        s1 = self.execute()
        self.assertEqual(s1["status"], "DONE")
        self.assertNotIn("已自动折叠的数据差异", self.calls[-1][3])
        review_event = next(e for e in s1["tasks"]["T1"]["history"] if e["step"] == "REVIEW")
        self.assertNotIn("folded_files", review_event)

    def test_scope_violation_precedes_folding(self):
        big_payload = json.dumps({"rows": ["v" * 100 for _ in range(360)]}, indent=2) + "\n"
        # 越界的大型 JSON 必须优先触发 scope_violation，不得绕过白名单
        self.configure(limit=20000)
        self.init(dict(self.task, allowed_files=["a.txt"]))
        self.fake.actions = [self.change(big_payload, "outside.json")]
        s2 = self.execute()
        self.assertEqual(s2["status"], "PAUSED")
        self.assertEqual(s2["pause_reason"], "scope_violation")

    @patch("src.engine.run_test", passing_suite)
    def test_review_prompt_max_bytes_folds_data_and_blocks_if_summary_over(self):
        (self.home / "config.local.toml").write_text(
            '[roles.review]\nrunner = "agy_cli"\nmodel = "gemini-4-neon-medium"\n'
            '[runners.agy_cli]\nprompt_max_bytes = 20000\n',
            encoding="utf-8",
        )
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
            "审查副本无旧版本历史，无法核对修改差异\n" + review_reply("BLOCKED", "缺少旧版本差异证据", coverage="NONE"),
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

    @patch("src.engine.run_test", passing_suite)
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

    @patch("src.engine.run_test", passing_suite)
    def test_review_modified_rename_only_folds_new_file(self):
        rows = [f'  "{"r" * 90}-{i:04d}"' for i in range(800)]
        original_json = "[\n" + ",\n".join(rows) + "\n]\n"
        new_big = json.dumps({"rows": ["c" * 100 for _ in range(460)]}, indent=2) + "\n"

        self.put("b.json", original_json)
        self.put("c.json", new_big)
        self.configure(limit=40000)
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

    @patch("src.engine.run_test", passing_suite)
    def test_review_folded_budget_counts_exact_serialized_section(self):
        from src import context as ctx

        big_payload = json.dumps({"rows": ["b" * 100 for _ in range(380)]}, indent=2) + "\n"
        task = dict(self.task, allowed_files=["big.json"])
        start = self.snapshots()
        self.put("big.json", big_payload)
        tree = self.snap.snapshot()
        cands = self.snap.fold_candidates(start, tree, ["auto.lock"])
        _, _, folded_stat, folded_meta = self.snap.patch_with_folded(
            start, tree, ["auto.lock"], cands)
        folded_text = ctx.format_folded(folded_stat, folded_meta)
        raw_text_len = len(folded_text.encode("utf-8"))
        section_len = len(f"已自动折叠的数据差异\n\n{folded_text}\n".encode("utf-8"))
        self.assertGreater(section_len, raw_text_len)
        (self.root / "big.json").unlink()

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

    @patch("src.engine.run_test", passing_suite)
    def test_review_folded_budget_includes_generated_stats(self):
        from src import context as ctx

        big_payload = json.dumps({"rows": ["s" * 100 for _ in range(380)]}, indent=2) + "\n"
        task = dict(self.task, allowed_files=["big.json"])
        start = self.snapshots()
        self.put("auto.lock", "lock-v1\n")
        self.put("big.json", big_payload)
        tree = self.snap.snapshot()
        cands = self.snap.fold_candidates(start, tree, ["auto.lock"])
        body, stats, folded_stat, folded_meta = self.snap.patch_with_folded(
            start, tree, ["auto.lock"], cands)
        folded_text = ctx.format_folded(folded_stat, folded_meta)
        without_stats = len(ctx.serialize_folded_patch(body, b"", folded_text))
        with_stats = len(ctx.serialize_folded_patch(body, stats, folded_text))
        self.assertGreater(with_stats, without_stats)
        (self.root / "auto.lock").unlink()
        (self.root / "big.json").unlink()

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

    def test_init_request_id_dedup_ready_locked_and_input_replacement(self):
        # 1) 首次带 request_id 初始化，不污染无编号语义；命中重试时不取仓库锁、run.lock 或分配新运行
        self.draft.write_text(json.dumps(dict(
            schema_version="1", project="demo", title="DEMO",
            tasks=[self.task], global_constraints=["避免改接口"],
        ), ensure_ascii=False), encoding="utf-8")
        eng1 = Engine(self.engine, self.fake.factory, home=self.home)
        s1 = eng1.init(self.draft, request_id="Req_01.a-b")
        self.assertFalse(eng1.reused)
        self.assertEqual(s1["status"], "READY")
        self.assertEqual(s1["request_id"], "Req_01.a-b")
        rid = s1["run_id"]
        run_dir = self.home / "runs" / rid
        runs_before = sorted(p.name for p in (self.home / "runs").iterdir())

        # READY 持 run.lock 与仓库锁期间重试：不取 RepoLock/run.lock，不调用 allocate_run，直接复用原运行
        with file_lock(run_dir / "run.lock"):
            eng2 = Engine(self.engine, self.fake.factory, home=self.home)
            with patch("src.engine.allocate_run", side_effect=AssertionError("命中不应分配新运行")), \
                    patch("src.engine.RepoLock", side_effect=AssertionError("命中不应触碰仓库锁")), \
                    patch("src.engine.Repository", side_effect=AssertionError("命中不应初始化仓库")):
                s2 = eng2.init(self.draft, request_id="Req_01.a-b")
        self.assertTrue(eng2.reused)
        self.assertEqual(s2["run_id"], rid)
        self.assertEqual(s2["status"], "READY")
        self.assertEqual(sorted(p.name for p in (self.home / "runs").iterdir()), runs_before)

        # 2) 直接传路径时，若在获取仓库锁期间任务单被外部替换，则中止初始化且不发布请求绑定、不残留仓库锁
        self.rid = rid
        self.execute("abort", reason="释放仓库锁用于下一场景")
        self.assertFalse((self.root / ".git/wb.lock").exists())

        real_acquire = RepoLock.acquire

        def acquire_then_mutate(lock_self):
            real_acquire(lock_self)
            self.draft.write_text(json.dumps(dict(
                schema_version="1", project="demo", title="MUTATED",
                tasks=[self.task], global_constraints=["避免改接口"],
            ), ensure_ascii=False), encoding="utf-8")

        eng3 = Engine(self.engine, self.fake.factory, home=self.home)
        with patch.object(RepoLock, "acquire", autospec=True, side_effect=acquire_then_mutate):
            with self.assertRaises(ValueError):
                eng3.init(self.draft, request_id="Req_Mutate")
        binding_path = self.home / "requests" / f"{request_key_hash('demo', 'Req_Mutate')}.json"
        self.assertFalse(binding_path.exists())
        self.assertFalse((self.root / ".git/wb.lock").exists())

    def test_init_request_publish_before_save_failure_window_and_lock_cleanup(self):
        # 原子发布绑定后，首次保存 READY 失败：返回 RequestUnavailable、按原约定释放仓库锁，后续重试仍报 RequestUnavailable
        self.draft.write_text(json.dumps(dict(
            schema_version="1", project="demo", title="DEMO",
            tasks=[self.task], global_constraints=["避免改接口"],
        ), ensure_ascii=False), encoding="utf-8")
        binding_path = self.home / "requests" / f"{request_key_hash('demo', 'Req_Crash')}.json"
        eng = Engine(self.engine, self.fake.factory, home=self.home)
        with patch("src.engine.report.save_state", side_effect=OSError("disk full")):
            with self.assertRaises(RequestUnavailable):
                eng.init(self.draft, request_id="Req_Crash")
        self.assertTrue(binding_path.is_file())
        self.assertFalse((self.root / ".git/wb.lock").exists())
        rid = json.loads(binding_path.read_text(encoding="utf-8"))["run_id"]
        self.assertFalse((self.home / "runs" / rid / "state.json").exists())

        # 重试同请求号必须报 RequestUnavailable，绝不重建新运行或修改绑定
        runs_before = sorted(p.name for p in (self.home / "runs").iterdir())
        with self.assertRaises(RequestUnavailable):
            Engine(self.engine, self.fake.factory, home=self.home).init(self.draft, request_id="Req_Crash")
        self.assertEqual(sorted(p.name for p in (self.home / "runs").iterdir()), runs_before)
        self.assertFalse((self.root / ".git/wb.lock").exists())

        # 绑定冲突仍优先报 RequestConflict，且不覆盖原绑定
        with self.assertRaises(RequestConflict):
            Engine(self.engine, self.fake.factory, home=self.home).init(
                self.draft, allow_dirty=True, request_id="Req_Crash")
        self.assertEqual(json.loads(binding_path.read_text(encoding="utf-8"))["run_id"], rid)

    @staticmethod
    def agy_wire_len(text: str) -> int:
        return len((json.dumps({"event": "user", "message": {"content": text}},
                               ensure_ascii=False) + "\n").encode("utf-8"))

    @patch("src.engine.run_test", passing_suite)
    def test_agy_wire_budget_consistent_across_implement_and_review(self):
        # 用同一次驳回返工测出首审与第二轮实施的完整传输长度。
        # REVIEW 无可折叠文件：包含大量引号与换行，使 wire 字节显著大于原始 UTF-8
        payload = '中文"引号"\\转义\n' * 120
        (self.home / "config.local.toml").write_text(
            '[roles.implement]\nrunner = "agy_cli"\nmodel = "gemini-4-neon-medium"\n'
            '[roles.review]\nrunner = "agy_cli"\nmodel = "gemini-4-neon-medium"\n'
            '[runners.agy_cli]\nprompt_max_bytes = 180000\n',
            encoding="utf-8",
        )
        self.init(self.task)
        self.fake.actions = [self.change(payload), REJECT, self.change(payload + "ok\n"), PASS]
        s_probe = self.execute()
        self.assertEqual(s_probe["status"], "DONE")
        review_prompt = self.calls[1][3]
        raw_len = len(review_prompt.encode("utf-8"))
        wire_len = self.agy_wire_len(review_prompt)
        self.assertGreater(wire_len, raw_len + 100)
        r2_full_impl = self.calls[2][3]
        r2_raw = len(r2_full_impl.encode("utf-8"))
        r2_wire = self.agy_wire_len(r2_full_impl)
        self.assertGreater(r2_wire, r2_raw)

        # 上限设在 raw_len 与 wire_len 之间（wire_len - 1）：审查必须在发送前阻断，不得调用 runner
        # 复原初始 a.txt 内容，保证两轮 diff 与提示词字节数完全一致
        self.git("checkout", "--", "a.txt")
        (self.home / "config.local.toml").write_text(
            '[roles.review]\nrunner = "agy_cli"\nmodel = "gemini-4-neon-medium"\n'
            f'[runners.agy_cli]\nprompt_max_bytes = {wire_len - 1}\n',
            encoding="utf-8",
        )
        self.calls.clear()
        self.init(self.task)
        self.fake.actions = [self.change(payload), PASS]
        s_over = self.execute()
        self.assertEqual(s_over["status"], "PAUSED")
        self.assertEqual(s_over["pause_reason"], "diff_too_large")
        self.assertEqual([c[0] for c in self.calls], ["IMPLEMENT"])

        # 提高到恰好等于 wire_len：允许通过并完成
        (self.home / "config.local.toml").write_text(
            '[roles.review]\nrunner = "agy_cli"\nmodel = "gemini-4-neon-medium"\n'
            f'[runners.agy_cli]\nprompt_max_bytes = {wire_len}\n',
            encoding="utf-8",
        )
        s_exact = self.execute()
        self.assertEqual(s_exact["status"], "DONE")
        self.assertEqual([c[0] for c in self.calls], ["IMPLEMENT", "REVIEW"])
        self.assertEqual(self.agy_wire_len(self.calls[1][3]), wire_len)

        # IMPLEMENT 降级：全量差异下 raw_len <= limit < wire_len，必须降级为 --stat 使 wire <= limit
        self.git("checkout", "--", "a.txt")
        (self.home / "config.local.toml").write_text(
            '[roles.implement]\nrunner = "agy_cli"\nmodel = "gemini-4-neon-medium"\n'
            f'[runners.agy_cli]\nprompt_max_bytes = {r2_wire - 1}\n',
            encoding="utf-8",
        )
        self.calls.clear()
        self.init(self.task)
        self.fake.actions = [self.change(payload), REJECT, self.change(payload + "ok\n"), PASS]
        s_impl = self.execute()
        self.assertEqual(s_impl["status"], "DONE")
        self.assertIn("diff --git a/a.txt b/a.txt", r2_full_impl)
        self.assertNotIn("diff --git a/a.txt b/a.txt", self.calls[2][3])
        self.assertLessEqual(self.agy_wire_len(self.calls[2][3]), r2_wire - 1)

    @patch("src.engine.run_test", passing_suite)
    def test_agy_wire_budget_folds_escaped_json(self):
        # REVIEW 折叠循环：未折叠时 raw_len <= limit < wire_len，必须触发折叠使最终 wire <= limit
        big_json = json.dumps({"rows": ['值"x"' * 20 for _ in range(380)]}, ensure_ascii=False, indent=2) + "\n"
        task_fold = dict(self.task, allowed_files=["a.txt", "big.json"])
        (self.home / "config.local.toml").write_text(
            '[roles.review]\nrunner = "agy_cli"\nmodel = "gemini-4-neon-medium"\n'
            '[runners.agy_cli]\nprompt_max_bytes = 180000\n',
            encoding="utf-8",
        )
        self.init(task_fold)
        self.fake.actions = [lambda: (self.put("a.txt", "ok\n"), self.put("big.json", big_json), "done")[-1], PASS]
        self.execute()
        unfolded_review = self.calls[1][3]
        unfolded_raw = len(unfolded_review.encode("utf-8"))
        unfolded_wire = self.agy_wire_len(unfolded_review)
        self.assertGreater(unfolded_wire, unfolded_raw)

        (self.root / "big.json").unlink()
        self.git("checkout", "--", "a.txt")
        (self.home / "config.local.toml").write_text(
            '[roles.review]\nrunner = "agy_cli"\nmodel = "gemini-4-neon-medium"\n'
            f'[runners.agy_cli]\nprompt_max_bytes = {unfolded_wire - 1}\n',
            encoding="utf-8",
        )
        self.calls.clear()
        self.init(task_fold)
        self.fake.actions = [lambda: (self.put("a.txt", "ok\n"), self.put("big.json", big_json), "done")[-1], PASS]
        s_folded = self.execute()
        self.assertEqual(s_folded["status"], "DONE")
        self.assertIn("已自动折叠的数据差异", self.calls[1][3])
        self.assertLessEqual(self.agy_wire_len(self.calls[1][3]), unfolded_wire - 1)

    def test_failed_log_cleared_after_pass_and_legacy_state_compat(self):
        from src import context as ctx

        self.configure(test="assert open('a.txt').read() != 'bad', 'OLD_' + 'FAIL_MARKER'", budget=2)
        self.init()
        # 失败 → 成功 → 驳回返工 → 成功通过
        self.fake.actions = [self.change("bad"), self.change("ok"), REJECT, self.change("fixed"), PASS]
        s = self.execute()
        self.assertEqual(s["status"], "DONE")
        # R2 实施（紧跟真实测试失败）仍须包含失败日志
        self.assertIn("上次失败日志", self.calls[1][3])
        self.assertIn("OLD_FAIL_MARKER", self.calls[1][3])
        # R3 实施（R2 测试已通过、仅因审查驳回返工）不得再携带旧失败日志，但保留驳回意见
        self.assertNotIn("上次失败日志", self.calls[3][3])
        self.assertNotIn("OLD_FAIL_MARKER", self.calls[3][3])
        self.assertIn("具体问题", self.calls[3][3])
        # 历史事件与原始失败日志文件均须保留
        failed_events = [e for e in s["tasks"]["T1"]["history"]
                         if e["step"] == "TEST" and e["result"] == "FAILED"]
        self.assertEqual(len(failed_events), 1)
        failed_log_rel = failed_events[0]["tests"][0]["log"]
        self.assertTrue((self.folder / failed_log_rel).is_file())
        self.assertNotIn("failed_log", s["tasks"]["T1"])

        # 兼容旧状态：即便历史 state.json 未清理 failed_log，只要后续测试已通过也不得拼入实施提示词
        legacy_state = json.loads(self.state_path.read_bytes())
        legacy_state["tasks"]["T1"]["failed_log"] = failed_log_rel
        prompt_legacy, _ = ctx.build(self.engine, self.folder, "implement", "prompts/implement.md",
                                     legacy_state, self.task, {"unit": ["echo"]}, b"", b"", "")
        self.assertNotIn("上次失败日志", prompt_legacy)
        self.assertNotIn("OLD_FAIL_MARKER", prompt_legacy)
        # 即使 tested_tree 已清空，只要最近一次 TEST 事件为 OK，旧 failed_log 也不得复活
        legacy_state["tasks"]["T1"]["tested_tree"] = None
        prompt_legacy2, _ = ctx.build(self.engine, self.folder, "implement", "prompts/implement.md",
                                      legacy_state, self.task, {"unit": ["echo"]}, b"", b"", "")
        self.assertNotIn("上次失败日志", prompt_legacy2)
        self.assertNotIn("OLD_FAIL_MARKER", prompt_legacy2)

    def test_review_prompt_trims_passed_suite_and_keeps_control_and_timeline(self):
        from src import context as ctx

        self.put("a.txt", "old")
        self.commit()
        test_code = (
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_val(self):\n"
            "        val = open('a.txt').read()\n"
            "        self.assertEqual(val, 'fixed', 'KEY_REGRESSION_REASON')\n"
            "        for i in range(60):\n"
            "            print(f'VERBOSE_NOISE_{i:03d}')\n"
            "if __name__ == '__main__':\n"
            "    unittest.main()\n"
        )
        self.configure(test="import subprocess, sys; sys.exit(subprocess.call([sys.executable, 'tests/test_r.py']))")
        task = dict(self.task, allowed_files=["a.txt", "tests/test_r.py"],
                    regression_tests=["tests/test_r.py"])
        self.init(task)

        def impl():
            self.put("tests/test_r.py", test_code)
            self.put("a.txt", "fixed")
            return "impl"

        self.fake.actions = [impl, PASS]
        s = self.execute(profile="codex")
        self.assertEqual(s["status"], "DONE")
        review_prompt = self.calls[1][3]
        # 成功套件保留命令、退出码与简短结果，但不得把冗长尾部塞进审查提示词
        self.assertIn("退出码 0", review_prompt)
        self.assertIn("Ran 1 test", review_prompt)
        self.assertIn("OK", review_prompt)
        self.assertNotIn("VERBOSE_NOISE_000", review_prompt)
        self.assertNotIn("VERBOSE_NOISE_059", review_prompt)
        # 回归对照仍保留触发断言、失败位置与结论（独立核验对照段落，避免被补丁正文误匹配）
        control_section = review_prompt.split("回归对照（", 1)[1].split("\n\n测试 ", 1)[0]
        self.assertIn("KEY_REGRESSION_REASON", control_section)
        self.assertIn("test_val", control_section)
        self.assertIn("FAILED (failures=1)", control_section)

        # 时序证据仍然保留
        impl_event = next(e for e in s["tasks"]["T1"]["history"] if e["step"] == "IMPLEMENT")
        impl_log = (self.folder / impl_event["output"]).with_suffix(".stderr.log")
        impl_log.write_text("diff --git a/tests/test_r.py b/tests/test_r.py\nFAILED (failures=1)\n"
                            "diff --git a/a.txt b/a.txt\nOK\n", encoding="utf-8")
        rebuilt, _ = ctx.build(self.engine, self.folder, "review", "prompts/review.md",
                               s, task, {"unit": ["echo"]}, b"", b"", "")
        self.assertIn("实施日志摘录（供交叉核对）", rebuilt)
        self.assertIn("FAILED (failures=1)", rebuilt)

    def test_long_failure_log_preserves_evidence_for_control_and_implement(self):
        self.put("a.txt", "old")
        self.commit()
        test_code = (
            "import sys, unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_long_fail(self):\n"
            "        val = open('a.txt').read()\n"
            "        self.assertEqual(val, 'fixed', 'LONG_' + 'FAIL_REASON')\n"
            "if __name__ == '__main__':\n"
            "    res = unittest.main(exit=False).result\n"
            "    if not res.wasSuccessful():\n"
            "        sys.stderr.flush()\n"
            "        for i in range(600):\n"
            "            print(f'NOISE_AFTER_FAIL_{i:04d}_' + 'x' * 30, file=sys.stderr)\n"
            "        sys.exit(1)\n"
        )
        self.configure(test="import subprocess, sys; sys.exit(subprocess.call([sys.executable, 'tests/test_long.py']))",
                       budget=2)
        task = dict(self.task, allowed_files=["a.txt", "tests/test_long.py"],
                    regression_tests=["tests/test_long.py"])
        self.init(task)

        def impl_fail():
            self.put("tests/test_long.py", test_code)
            self.put("a.txt", "bad")
            return "impl fail"

        def impl_fix():
            self.put("a.txt", "fixed")
            return "impl fix"

        self.fake.actions = [impl_fail, impl_fix, PASS]
        s = self.execute()
        self.assertEqual(s["status"], "DONE")

        # 1) 独立核验 R2 实施提示词中的“上次失败日志”段
        failed_event = next(e for e in s["tasks"]["T1"]["history"]
                            if e["step"] == "TEST" and e["result"] == "FAILED")
        raw_failed_log = self.folder / failed_event["tests"][0]["log"]
        self.assertGreater(raw_failed_log.stat().st_size, 20480)
        r2_prompt = self.calls[1][3]
        self.assertIn("上次失败日志\n\n", r2_prompt)
        failed_section = r2_prompt.split("上次失败日志\n\n", 1)[1].split("\n\n当前差异", 1)[0]
        self.assertLessEqual(len(failed_section.encode("utf-8")), 20480)
        for token in ("test_long.py", "test_long_fail", "AssertionError",
                      "LONG_FAIL_REASON", "FAILED (failures=1)", "exit=1"):
            self.assertIn(token, failed_section)
        self.assertNotIn("NOISE_AFTER_FAIL_599", failed_section)

        # 2) 独立核验审查提示词中的“回归对照”段（与“当前差异”完全隔离）
        control_meta = s["tasks"]["T1"]["evidence"][0]["control"]
        raw_control_log = self.folder / control_meta["log"]
        self.assertGreater(raw_control_log.stat().st_size, 20480)
        review_prompt = self.calls[2][3]
        control_section = review_prompt.split("回归对照（", 1)[1].split("\n\n测试 ", 1)[0]
        control_parts = control_section.split("\n\n", 2)
        self.assertEqual(len(control_parts), 3)
        control_excerpt = control_parts[2]
        self.assertLessEqual(len(control_excerpt.encode("utf-8")), 20480)
        for token in ("test_long.py", "test_long_fail", "AssertionError",
                      "LONG_FAIL_REASON", "FAILED (failures=1)", "exit=1"):
            self.assertIn(token, control_excerpt)
        self.assertNotIn("NOISE_AFTER_FAIL_599", control_excerpt)

    def _retry_prompt_after_failure(self, script):
        # 让引擎自己保存失败证据并触发返工，直接构造 failed_log 无法验证这段状态转换。
        self.configure(test=script, budget=2)
        self.init()
        self.fake.actions = [self.change("bad"), self.change("fixed"), PASS]
        state = self.execute()
        self.assertEqual(state["status"], "DONE", state.get("pause_reason"))
        self.assertEqual([call[0] for call in self.calls], ["IMPLEMENT", "IMPLEMENT", "REVIEW"])
        task = state["tasks"]["T1"]
        tests = [e for e in task["history"] if e["step"] == "TEST"]
        self.assertEqual([e["result"] for e in tests], ["FAILED", "OK"])
        self.assertEqual([e["tests"][0]["code"] for e in tests], [1, 0])
        self.assertGreater((self.folder / tests[0]["tests"][0]["log"]).stat().st_size, 20480)
        self.assertNotIn("failed_log", task)
        return self.calls[1][3]

    def test_failure_log_benign_early_error_keeps_tail_cause(self):
        # 早期良性异常与文件行号 + 超过 20KB 构建日志 + 末尾真实普通报错
        script_benign = (
            "print('File \"helper.py\", line 10, in load')\n"
            "print('ValueError: benign fallback ignored')\n"
            "for i in range(600):\n"
            "    print(f'BUILD_STEP_{i:04d}_' + 'x' * 28)\n"
            "if open('a.txt').read() != 'fixed':\n"
            "    print('demo.py:12: error: REAL_' + 'TAIL_CAUSE')\n"
            "    raise SystemExit(1)\n"
        )
        r2_prompt = self._retry_prompt_after_failure(script_benign)
        failed_section = r2_prompt.split("上次失败日志\n\n", 1)[1].split("\n\n当前差异", 1)[0]
        self.assertLessEqual(len(failed_section.encode("utf-8")), 20480)
        self.assertIn("demo.py:12: error: REAL_TAIL_CAUSE", failed_section)
        self.assertIn("exit=1", failed_section)

    def test_failure_log_generic_header_keeps_tail_cause(self):
        # 通用 ERROR: 标题后隔多行才出现实际报错，不得被行窗口过滤
        script_header = (
            "for i in range(550):\n"
            "    print(f'PRE_BUILD_{i:04d}_' + 'x' * 28)\n"
            "if open('a.txt').read() != 'fixed':\n"
            "    print('ERROR: build failed')\n"
            "    for j in range(12):\n"
            "        print(f'build detail line {j}')\n"
            "    print('demo.py:12: error: AFTER_' + 'HEADER_CAUSE')\n"
            "    raise SystemExit(1)\n"
        )
        r2_prompt = self._retry_prompt_after_failure(script_header)
        failed_section = r2_prompt.split("上次失败日志\n\n", 1)[1].split("\n\n当前差异", 1)[0]
        self.assertLessEqual(len(failed_section.encode("utf-8")), 20480)
        self.assertIn("ERROR: build failed", failed_section)
        self.assertIn("demo.py:12: error: AFTER_HEADER_CAUSE", failed_section)
        self.assertIn("exit=1", failed_section)

    def test_long_plain_failure_log_keeps_actual_error_for_implement(self):
        script = (
            "for i in range(550):\n"
            "    print(f'PLAIN_BUILD_LOG_{i:04d}_' + 'x' * 25)\n"
            "if open('a.txt').read() != 'fixed':\n"
            "    print('demo.py:12: error: PLAIN_' + 'FAIL_CAUSE')\n"
            "    raise SystemExit(1)\n"
        )
        self.configure(test=script, budget=2)
        self.init()
        self.fake.actions = [self.change("bad"), self.change("fixed"), PASS]
        s = self.execute()
        self.assertEqual(s["status"], "DONE")

        failed_event = next(e for e in s["tasks"]["T1"]["history"]
                            if e["step"] == "TEST" and e["result"] == "FAILED")
        raw_failed_log = self.folder / failed_event["tests"][0]["log"]
        self.assertGreater(raw_failed_log.stat().st_size, 20480)
        r2_prompt = self.calls[1][3]
        self.assertIn("上次失败日志\n\n", r2_prompt)
        failed_section = r2_prompt.split("上次失败日志\n\n", 1)[1].split("\n\n当前差异", 1)[0]
        self.assertLessEqual(len(failed_section.encode("utf-8")), 20480)
        self.assertIn("demo.py:12: error: PLAIN_FAIL_CAUSE", failed_section)
        self.assertIn("exit=1", failed_section)

    def test_long_multiline_unittest_assertion_keeps_custom_reason(self):
        self.put("a.txt", "old")
        self.commit()
        test_code = (
            "import sys, unittest\n"
            "class T(unittest.TestCase):\n"
            "    maxDiff = None\n"
            "    def test_multiline_fail(self):\n"
            "        val = open('a.txt').read()\n"
            "        if val != 'fixed':\n"
            "            actual = '\\n'.join(f'line_{i:02d}_' + 'a' * 20 for i in range(25))\n"
            "            expected = actual + '\\nline_25_expected'\n"
            "            self.assertEqual(actual, expected, 'MULTILINE_' + 'FAIL_CAUSE')\n"
            "if __name__ == '__main__':\n"
            "    res = unittest.main(exit=False).result\n"
            "    if not res.wasSuccessful():\n"
            "        sys.stderr.flush()\n"
            "        for i in range(600):\n"
            "            print(f'ML_NOISE_AFTER_{i:04d}_' + 'x' * 30, file=sys.stderr)\n"
            "        sys.exit(1)\n"
        )
        self.configure(test="import subprocess, sys; sys.exit(subprocess.call([sys.executable, 'tests/test_ml.py']))",
                       budget=2)
        task = dict(self.task, allowed_files=["a.txt", "tests/test_ml.py"],
                    regression_tests=["tests/test_ml.py"])
        self.init(task)

        def impl_fail():
            self.put("tests/test_ml.py", test_code)
            self.put("a.txt", "bad")
            return "impl fail"

        def impl_fix():
            self.put("a.txt", "fixed")
            return "impl fix"

        self.fake.actions = [impl_fail, impl_fix, PASS]
        s = self.execute()
        self.assertEqual(s["status"], "DONE")

        # 1) R2 实施提示词中的“上次失败日志”须保留多行断言末尾的自定义原因
        failed_event = next(e for e in s["tasks"]["T1"]["history"]
                            if e["step"] == "TEST" and e["result"] == "FAILED")
        raw_failed_log = self.folder / failed_event["tests"][0]["log"]
        self.assertGreater(raw_failed_log.stat().st_size, 20480)
        r2_prompt = self.calls[1][3]
        failed_section = r2_prompt.split("上次失败日志\n\n", 1)[1].split("\n\n当前差异", 1)[0]
        self.assertLessEqual(len(failed_section.encode("utf-8")), 20480)
        for token in ("test_ml.py", "test_multiline_fail", "AssertionError",
                      "MULTILINE_FAIL_CAUSE", "FAILED (failures=1)", "exit=1"):
            self.assertIn(token, failed_section)
        self.assertNotIn("ML_NOISE_AFTER_599", failed_section)

        # 2) 审查提示词中的“回归对照”须同样保留多行断言末尾的自定义原因
        control_meta = s["tasks"]["T1"]["evidence"][0]["control"]
        raw_control_log = self.folder / control_meta["log"]
        self.assertGreater(raw_control_log.stat().st_size, 20480)
        review_prompt = self.calls[2][3]
        control_section = review_prompt.split("回归对照（", 1)[1].split("\n\n测试 ", 1)[0]
        control_parts = control_section.split("\n\n", 2)
        self.assertEqual(len(control_parts), 3)
        control_excerpt = control_parts[2]
        self.assertLessEqual(len(control_excerpt.encode("utf-8")), 20480)
        for token in ("test_ml.py", "test_multiline_fail", "AssertionError",
                      "MULTILINE_FAIL_CAUSE", "FAILED (failures=1)", "exit=1"):
            self.assertIn(token, control_excerpt)
        self.assertNotIn("ML_NOISE_AFTER_599", control_excerpt)

    def test_failure_log_block_separator_unindented_reason_and_long_single_line(self):
        self.put("a.txt", "old")
        self.commit()
        test_code = (
            "import sys, unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_block_and_long_line(self):\n"
            "        if open('a.txt').read() != 'fixed':\n"
            "            msg = (\n"
            "                'A' * 700 + 'MIDDLE_' + 'LONG_LINE_CAUSE' + 'B' * 700 + '\\n'\n"
            "                + '-' * 25 + '\\n'\n"
            "                + 'UNINDENTED_LINE_1\\n'\n"
            "                + 'UNINDENTED_' + 'LINE_2_CAUSE'\n"
            "            )\n"
            "            self.assertEqual(1, 0, msg)\n"
            "if __name__ == '__main__':\n"
            "    res = unittest.main(exit=False).result\n"
            "    if not res.wasSuccessful():\n"
            "        sys.stderr.flush()\n"
            "        for i in range(700):\n"
            "            print(f'MID_NOISE_{i:04d}_' + 'z' * 30, file=sys.stderr)\n"
            "        print('FINAL_TAIL_' + 'ERROR_LINE', file=sys.stderr)\n"
            "        sys.exit(1)\n"
        )
        self.configure(
            test="import subprocess, sys; sys.exit(subprocess.call([sys.executable, 'tests/test_edge.py']))",
            budget=2,
        )
        task = dict(self.task, allowed_files=["a.txt", "tests/test_edge.py"],
                    regression_tests=["tests/test_edge.py"])
        self.init(task)

        def impl_fail():
            self.put("tests/test_edge.py", test_code)
            self.put("a.txt", "bad")
            return "impl fail"

        def impl_fix():
            self.put("a.txt", "fixed")
            return "impl fix"

        self.fake.actions = [impl_fail, impl_fix, PASS]
        s = self.execute()
        self.assertEqual(s["status"], "DONE")

        # 同时核验实施失败日志与审查回归对照
        r2_prompt = self.calls[1][3]
        failed_section = r2_prompt.split("上次失败日志\n\n", 1)[1].split("\n\n当前差异", 1)[0]
        review_prompt = self.calls[2][3]
        control_excerpt = review_prompt.split("回归对照（", 1)[1].split("\n\n测试 ", 1)[0].split("\n\n", 2)[2]

        for label, excerpt in (("implement", failed_section), ("control", control_excerpt)):
            with self.subTest(label=label):
                self.assertLessEqual(len(excerpt.encode("utf-8")), 20480)
                for token in ("FAIL: test_block_and_long_line", "MIDDLE_LONG_LINE_CAUSE",
                              "-" * 25, "UNINDENTED_LINE_1", "UNINDENTED_LINE_2_CAUSE",
                              "FINAL_TAIL_ERROR_LINE", "exit=1"):
                    self.assertIn(token, excerpt)
                # 确认顺序正确且中段预算外噪音被省略
                self.assertLess(excerpt.index("MIDDLE_LONG_LINE_CAUSE"),
                                excerpt.index("FINAL_TAIL_ERROR_LINE"))
                self.assertNotIn("MID_NOISE_0450_", excerpt)

    @patch("src.engine.run_test", passing_suite)
    def test_incremental_review_receipt_changed_during_review(self):
        self.configure(budget=2)
        self.init(self.task, dict(self.task, id="T2"))
        body = "".join(f"row {i}\n" for i in range(100))
        saved = {}

        def review():
            task = json.loads(self.state_path.read_bytes())["tasks"]["T1"]
            self.assertIn("增量复审说明", self.calls[-1][3])
            saved["path"] = self.folder / task["last_review"]
            saved["raw"] = saved["path"].read_bytes()
            (self.folder / task["last_review"]).write_text("changed", encoding="utf-8")
            return PASS

        self.fake.actions = [self.change(body), review_reply("REJECT", "修复"),
                             self.change(body + "fix\n"), review]
        self.assertEqual(self.execute()["pause_reason"], "review_blocked")
        saved["path"].write_bytes(saved["raw"])
        approved = self.execute("approve", reason="已核验")
        self.assertIsNone(approved["post"])
        self.fake.actions = [self.change("next"), PASS]
        self.assertEqual(self.execute()["status"], "DONE")

    def test_c2_material_failure_approval(self):
        (self.home / "config.local.toml").write_text(
            '[roles.review]\nrunner = "agy_cli"\nmodel = "gemini-4-neon-medium"\n', encoding="utf-8")
        self.init()
        body = "row\n" * 100
        self.fake.actions = [self.change(body), review_reply("REJECT", "修复"),
                             self.change(body + "fix\n"), PASS]
        with patch("src.engine.Snapshots.write_review_materials", create=True, side_effect=OSError("导出失败")):
            self.assertEqual(self.execute()["pause_reason"], "review_blocked")
            self.assertEqual(self.execute("approve", reason="核验")["pause_reason"], "review_blocked")
        self.assertEqual(self.execute("approve", reason="恢复")["current_step"], "FINAL")

    def test_approval_requires_suite_log(self):
        self._check_approval_log(control=False)

    def test_approval_requires_control_log(self):
        self._check_approval_log(control=True)

    def _check_approval_log(self, control):
        self.prepare_regression()
        self.fake.actions = [self.write_fix, review_reply("BLOCKED", "需要核验", coverage="NONE")]
        state = self.execute()
        self.assertEqual(state["pause_reason"], "review_blocked")
        suite = state["tasks"]["T1"]["evidence"][0]
        log = self.folder / (suite["control"] if control else suite)["log"]
        held = log.with_suffix(".held")
        log.rename(held)
        try:
            state = self.execute("approve", reason="日志尚未恢复")
        finally:
            held.rename(log)
        self.assertEqual(state["pause_reason"], "review_blocked")
        self.assertIsNone(state["tasks"]["T1"]["done_tree"])
        self.assertEqual(self.execute("approve", reason="已恢复证据")["current_step"], "FINAL")
        self.assertEqual(len(self.calls), 2)

    @patch("src.engine.run_test", passing_suite)
    def test_cr_receipts_keep_valid_verdict_and_reject_baseline(self):
        self.init()
        body = "row\n" * 100
        self.fake.actions = [
            self.change(body), review_reply("REJECT", "修复").replace("\n", "\r"),
            self.change(body + "fix\n"), review_reply("PASS", "通过").replace("\n", "\r"),
        ]
        state = self.execute()
        self.assertEqual(state["status"], "DONE")
        reviews = [e for e in state["tasks"]["T1"]["history"] if e["step"] == "REVIEW"]
        self.assertEqual([e.get("review_mode") for e in reviews], ["full", "incremental"])
        self.assertEqual([e.get("coverage") for e in reviews], ["FULL", "FULL"])

    @patch("src.engine.run_test", passing_suite)
    def test_review_materials_rechecked_after_unchanged_implementation(self):
        (self.home / "config.local.toml").write_text(
            '[roles.review]\nrunner = "agy_cli"\nmodel = "gemini-4-neon-medium"\n', encoding="utf-8")
        self.init()
        body = "row\n" * 100
        self.fake.actions = [self.change(body), review_reply("REJECT", "需修改"),
                             self.change(body + "fix\n"), "没有新改动"]
        with patch("src.engine.Snapshots.write_review_materials", create=True,
                   side_effect=OSError("导出失败")) as export:
            self.assertEqual(self.execute()["pause_reason"], "review_blocked")
            self.assertEqual(self.execute(from_step="implement")["pause_reason"], "no_changes")
            attempts = export.call_count
            state = self.execute("approve", reason="核验未变版本")
            self.assertEqual(state["pause_reason"], "review_blocked")
            self.assertEqual(export.call_count, attempts + 1)
            self.assertIsNone(state["tasks"]["T1"]["done_tree"])
        self.assertEqual(self.execute("approve", reason="材料恢复")["current_step"], "FINAL")
        self.assertEqual(len(self.calls), 4)

    @patch("src.engine.run_test", passing_suite)
    def test_review_mixed_line_endings_cannot_hide_partial_coverage(self):
        self.init()
        self.fake.actions = [self.change("edit"), "备注\r" + review_reply(coverage="PARTIAL")]
        self.assertEqual(self.execute()["pause_reason"], "review_blocked")

    @patch("src.engine.run_test", passing_suite)
    def test_review_conflicting_coverage_blocks_pass_and_incremental_base(self):
        self.init()
        body = "row\n" * 100
        conflict = '"coverage": "NONE", "coverage":'
        self.fake.actions = [self.change(body), "备注\r" + review_reply("REJECT").replace('"coverage":', conflict),
                             REJECT, self.change(body + "fix\n"), PASS.replace('"coverage":', conflict)]
        first = self.execute()
        self.assertEqual(first["pause_reason"], "verdict_parse_failed")
        self.assertFalse(first["tasks"]["T1"].get("last_rejected_tree"))
        state = self.execute(from_step="review")
        reviews = [e for e in state["tasks"]["T1"]["history"] if e["step"] == "REVIEW"]
        self.assertEqual(state["pause_reason"], "verdict_parse_failed")
        self.assertEqual([e["review_mode"] for e in reviews], ["full"] * 3)
        self.assertIsNone(reviews[-1]["verdict"])

    def test_review_focus_follows_rejections_not_failed_tests(self):
        self.configure(test="assert open('a.txt').read() != 'bad'", budget=3)
        self.init()

        def edit(value):
            def apply():
                self.put("auto.lock", value)
                return self.change(value)()
            return apply

        self.fake.actions = [self.change("bad"), edit("first"), REJECT,
                             edit("second"), REJECT, self.change("third"), PASS]
        state = self.execute()
        self.assertEqual(state["status"], "DONE")
        prompts = [call[3] for call in self.calls if call[0] == "REVIEW"]
        self.assertEqual(len(prompts), 3)
        for prompt, stage in zip(prompts, ("首审", "复审", "收尾复审")):
            self.assertIn("审查阶段：" + stage, prompt)
        # 同时验证真实生成文件统计、上轮回执和测试证据均出现在补丁之前。
        r2_impl = self.calls[3][3]
        r2_review = prompts[1]
        check_evidence_order(self, r2_impl, r2_review)

    def _check_invalid_coverage(self, reply, reason="verdict_parse_failed"):
        # 每个输入都独立走首次审查，再确认显式重审仍会生成新的阻塞裁决。
        self.init()
        self.fake.actions = [self.change("edit"), reply]
        for attempt in (1, 2):
            if attempt == 2:
                self.fake.actions = [reply]
            state = self.execute() if attempt == 1 else self.execute(from_step="review")
            self.assertEqual(state["status"], "PAUSED", (reply, attempt))
            self.assertEqual(state["pause_reason"], reason)
            reviews = [e for e in state["tasks"]["T1"]["history"] if e["step"] == "REVIEW"]
            self.assertEqual(len(reviews), attempt)
            self.assertEqual([call[0] for call in self.calls], ["IMPLEMENT"] + ["REVIEW"] * attempt)
            self.assertEqual(reviews[-1]["review_mode"], "full")
            self.assertNotIn("coverage", reviews[-1])
            if reason == "review_blocked":
                self.assertEqual(reviews[-1]["raw_verdict"], "PASS")
                self.assertEqual(reviews[-1]["verdict"], "BLOCKED")
            else:
                self.assertIsNone(reviews[-1]["verdict"])

    def test_incomplete_coverage_blocks_pass(self):
        self._check_invalid_coverage(review_reply(coverage="PARTIAL"), "review_blocked")

    def test_misplaced_coverage_blocks_pass(self):
        self._check_invalid_coverage('"coverage": "FULL"\n' + PASS.replace('"coverage": "FULL", ', ''))

    def test_duplicate_coverage_blocks_pass(self):
        self._check_invalid_coverage(PASS.replace('"coverage":', '"coverage": "FULL", "coverage":'))

    def test_conflicting_coverage_blocks_pass(self):
        self._check_invalid_coverage(PASS.replace('"coverage":', '"coverage": "NONE", "coverage":'))

    def test_bom_incomplete_coverage_blocks_pass(self):
        self._check_invalid_coverage("\ufeff" + review_reply(coverage="PARTIAL"), "review_blocked")

    def test_bom_conflicting_coverage_blocks_pass(self):
        self._check_invalid_coverage("\ufeff" + PASS.replace('"coverage":', '"coverage": "NONE", "coverage":'))

    @patch("src.engine.run_test", passing_suite)
    def test_inline_pass_without_coverage_is_rejected(self):
        self._check_invalid_coverage(PASS.replace('"coverage": "FULL", ', ''))

    @patch("src.engine.run_test", passing_suite)
    def test_uncovered_reject_keeps_next_review_full(self):
        base_body = "\n".join(f"line_{i:02d}" for i in range(40)) + "\n"
        self.configure(budget=3)
        self.init()
        self.fake.actions = [
            self.change(base_body),
            REJECT,
            self.change(base_body.replace("line_01", "line_01_fix")),
            PASS,
        ]
        s = self.execute()
        self.assertEqual(s["status"], "DONE")
        revs = [e for e in s["tasks"]["T1"]["history"] if e["step"] == "REVIEW"]
        self.assertEqual(revs[1].get("review_mode"), "full")
        self.assertIsNotNone(s["tasks"]["T1"].get("last_rejected_tree"))

    def _incremental_verdict(self, reply):
        body = "\n".join(f"line_{i:02d}" for i in range(40)) + "\n"
        self.configure(budget=3)
        self.init()
        self.fake.actions = [
            self.change(body), "遗留项A\n" + review_reply("REJECT", "需修复"),
            self.change(body.replace("line_01", "line_01_fix")), reply,
        ]
        state = self.execute()
        reviews = [e for e in state["tasks"]["T1"]["history"] if e["step"] == "REVIEW"]
        self.assertEqual([e["review_mode"] for e in reviews], ["full", "incremental"])
        return state, reviews[-1]

    @patch("src.engine.run_test", passing_suite)
    def test_incremental_pass_requires_coverage(self):
        state, review = self._incremental_verdict(review_reply(coverage="NONE"))
        self.assertEqual(state["status"], "PAUSED")
        self.assertEqual(state["pause_reason"], "review_blocked")
        self.assertEqual(review["raw_verdict"], "PASS")
        self.assertEqual(review["verdict"], "BLOCKED")

    @patch("src.engine.run_test", passing_suite)
    def test_incremental_pass_with_full_coverage(self):
        state, review = self._incremental_verdict(PASS)
        self.assertEqual(state["status"], "DONE")
        self.assertEqual(review["coverage"], "FULL")
        self.assertEqual(review["verdict"], "PASS")

    @patch("src.engine.run_test", passing_suite)
    def test_incremental_review_two_consecutive_rounds_and_restored_file(self):
        self.put("a.txt", "start_a\n")
        self.put("b.txt", "start_b\n")
        self.put("auto.lock", "lock_0\n")
        self.commit()
        big_a = "\n".join(f"body_{i:02d}_content" for i in range(45)) + "\n"
        task = dict(self.task, allowed_files=["a.txt", "b.txt"])
        self.configure(budget=4)
        self.init(task)

        def r1_impl():
            self.put("a.txt", big_a)
            self.put("b.txt", "temp_b_change\n")
            self.put("auto.lock", "lock_1\n")
            return "r1"

        def r2_impl():
            # 小幅修改 a.txt，同时把 b.txt 恢复回任务起点
            self.put("a.txt", big_a.replace("body_05_content", "body_05_fixed"))
            self.put("b.txt", "start_b\n")
            return "r2"

        def r3_impl():
            self.put("a.txt", big_a.replace("body_05_content", "body_05_fixed").replace(
                "body_10_content", "body_10_fixed"))
            return "r3"

        self.fake.actions = [
            r1_impl,
            "第一轮阻塞项：修复 body_05 并恢复 b.txt\n" + review_reply("REJECT", "R1驳回"),
            r2_impl,
            "第二轮阻塞项：修复 body_10\n" + review_reply("REJECT", "R2驳回"),
            r3_impl,
            "全部核实\n" + review_reply("PASS", "R3通过"),
        ]
        s = self.execute(profile="codex")
        self.assertEqual(s["status"], "DONE")
        revs = [e for e in s["tasks"]["T1"]["history"] if e["step"] == "REVIEW"]
        self.assertEqual([r.get("review_mode") for r in revs], ["full", "incremental", "incremental"])
        self.assertEqual(revs[1]["review_base_tree"], revs[0]["tree"])
        self.assertEqual(revs[1]["review_base_seq"], revs[0]["seq"])
        self.assertEqual(revs[2]["review_base_tree"], revs[1]["tree"])
        self.assertEqual(revs[2]["review_base_seq"], revs[1]["seq"])

        # R2 增量提示词包含：基准、累计变更清单、完整本轮差异（含恢复到起点的 b.txt）、R1 驳回原文、只读 Git 补查命令
        r2_prompt = self.calls[3][3]
        self.assertIn(revs[0]["tree"], r2_prompt)
        self.assertIn("第一轮阻塞项：修复 body_05 并恢复 b.txt", r2_prompt)
        self.assertIn("b.txt", r2_prompt)
        self.assertIn("-temp_b_change", r2_prompt)
        self.assertIn("+start_b", r2_prompt)
        self.assertIn("--no-ext-diff --no-textconv", r2_prompt)
        self.assertIn(s["tasks"]["T1"]["tree_pre"], r2_prompt)
        self.assertIn("--stat", r2_prompt)
        self.assertIn("auto.lock", r2_prompt)

        # R3 连续第二轮增量以 R2 为基准，包含 R2 驳回原文而非 R1
        r3_prompt = self.calls[5][3]
        self.assertIn(revs[1]["tree"], r3_prompt)
        self.assertIn("第二轮阻塞项：修复 body_10", r3_prompt)
        self.assertNotIn("第一轮阻塞项：修复 body_05 并恢复 b.txt", r3_prompt)
        self.assertIn("body_10_fixed", r3_prompt)
        self.assertNotIn("body_05_fixed\n", r3_prompt.split("当前差异", 1)[1])

    review_rows = "\n".join(f"item_{i:02d}_value" for i in range(45)) + "\n"
    covered_reject = "阻塞项\n" + review_reply("REJECT", "驳回")
    covered_pass = review_reply("PASS", "通过")

    @patch("src.engine.run_test", passing_suite)
    def test_full_review_after_rollback(self):
        # 回滚后必须重新全量
        self.configure(budget=0)
        self.init()
        self.fake.actions = [self.change(self.review_rows), self.covered_reject]
        self.assertEqual(self.execute()["pause_reason"], "max_revisions")
        self.assertEqual(self.execute("rollback")["pause_reason"], "rolled_back")
        self.fake.actions = [self.change(self.review_rows.replace("item_01", "item_01_x")), PASS]
        s_rb = self.execute()
        self.assertEqual(s_rb["status"], "DONE")
        revs_rb = [e for e in s_rb["tasks"]["T1"]["history"] if e["step"] == "REVIEW"]
        self.assertEqual(revs_rb[-1].get("review_mode"), "full")

    @patch("src.engine.run_test", passing_suite)
    def test_full_review_after_scope_change(self):
        # 授权范围自基准变化（allow_scope_override）后必须全量
        self.configure(budget=3)
        self.init()
        self.fake.actions = [self.change(self.review_rows), self.covered_reject, self.change("extra\n", "extra.txt")]
        self.assertEqual(self.execute()["pause_reason"], "scope_violation")
        self.fake.actions = [PASS]
        s_scope = self.execute(allow_scope_override=True, reason="放行额外文件")
        self.assertEqual(s_scope["status"], "DONE")
        revs_scope = [e for e in s_scope["tasks"]["T1"]["history"] if e["step"] == "REVIEW"]
        self.assertEqual(revs_scope[-1].get("review_mode"), "full")

    @patch("src.engine.run_test", passing_suite)
    def test_full_review_on_explicit_retry(self):
        # 显式同版本重审（from_step=review）回退全量
        self.configure(budget=3)
        self.init()
        self.fake.actions = [
            self.change(self.review_rows),
            self.covered_reject,
            self.change(self.review_rows.replace("item_02", "item_02_fix")),
            review_reply("BLOCKED", "先暂停", coverage="NONE"),
        ]
        s_blk = self.execute()
        self.assertEqual(s_blk["pause_reason"], "review_blocked")
        revs_blk = [e for e in s_blk["tasks"]["T1"]["history"] if e["step"] == "REVIEW"]
        self.assertEqual(revs_blk[-1].get("review_mode"), "incremental")
        self.fake.actions = [self.covered_pass]
        s_explicit = self.execute(from_step="review")
        self.assertEqual(s_explicit["status"], "DONE")
        revs_exp = [e for e in s_explicit["tasks"]["T1"]["history"] if e["step"] == "REVIEW"]
        self.assertEqual(revs_exp[-1].get("review_mode"), "full")

    @patch("src.engine.run_test", passing_suite)
    def test_full_review_when_increment_larger(self):
        # 增量不小于累计（全部改写超过累计体积）回退全量
        self.configure(budget=3)
        self.init()
        small_a = "short_v1\n"
        self.fake.actions = [
            self.change(small_a),
            self.covered_reject,
            self.change((self.root / "a.txt").read_text()),  # 恢复到起点：累计为 0，增量 > 0
            PASS,
        ]
        s_size = self.execute()
        self.assertEqual(s_size["status"], "DONE")
        revs_size = [e for e in s_size["tasks"]["T1"]["history"] if e["step"] == "REVIEW"]
        self.assertEqual(revs_size[-1].get("review_mode"), "full")

    def test_incremental_review_retains_base_during_control_retry(self):
        # 同树补证（evidence 为 REGRESSION）保留增量且仍绑定原基准驳回，不借用后来 BLOCKED 的 last_review
        test_code = (
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_ok(self):\n"
            "        self.assertIn('item_03_fixed', open('a.txt').read())\n"
            "if __name__ == '__main__':\n"
            "    unittest.main()\n"
        )
        self.configure(test="import subprocess, sys; sys.exit(subprocess.call([sys.executable, 'tests/test_inc.py']))",
                       budget=3)
        task = dict(self.task, allowed_files=["a.txt", "tests/test_inc.py"])
        self.init(task)

        def r1_add():
            self.put("a.txt", self.review_rows)
            self.put("tests/test_inc.py", "import unittest\nclass T(unittest.TestCase):\n"
                                          "    def test_ok(self): self.assertTrue(True)\n"
                                          "if __name__ == '__main__': unittest.main()\n")
            return "r1"

        def r2_fix():
            self.put("a.txt", self.review_rows.replace("item_03_value", "item_03_fixed"))
            self.put("tests/test_inc.py", test_code)
            return "r2"

        self.fake.actions = [
            r1_add,
            "基准驳回唯一标识_R1\n" + review_reply("REJECT", "需修复"),
            r2_fix,
            "不要借用这条BLOCKED回执\n" + REQUEST_CONTROL,
            self.covered_pass,
        ]
        s_ctrl = self.execute(profile="codex")
        self.assertEqual(s_ctrl["status"], "DONE", (s_ctrl["pause_reason"], s_ctrl["pause_detail"]))
        revs_ctrl = [e for e in s_ctrl["tasks"]["T1"]["history"] if e["step"] == "REVIEW"]
        self.assertEqual([r.get("review_mode") for r in revs_ctrl], ["full", "incremental", "incremental"])
        last_review_prompt = self.calls[-1][3]
        self.assertIn("基准驳回唯一标识_R1", last_review_prompt)
        self.assertNotIn("不要借用这条BLOCKED回执", last_review_prompt)
        self.assertIn("回归对照", last_review_prompt)

    receipt_rows = "\n".join(f"row_{i:02d}_data" for i in range(45)) + "\n"

    def _pause_at_covered_rejection(self):
        self.configure(budget=0)
        self.init()
        self.fake.actions = [self.change(self.receipt_rows), self.covered_reject]
        self.assertEqual(self.execute()["pause_reason"], "max_revisions")

    @patch("src.engine.run_test", passing_suite)
    def test_json_receipt_decision_survives_missing_rejection(self):
        self._pause_at_covered_rejection()
        task = json.loads(self.state_path.read_bytes())["tasks"]["T1"]
        receipt = self.folder / task["last_review"]
        original = receipt.read_bytes()

        def ask():
            receipt.unlink()
            return impl_reply("NEED_DECISION", "如何处理边界？")

        self.fake.actions = [ask, self.change("fixed"), PASS]
        paused = self.execute(from_step="implement")
        self.assertEqual(paused["pause_reason"], "need_decision")
        self.assertEqual(paused["pause_detail"], "如何处理边界？")
        with self.assertRaises(ValueError):
            self.execute(from_step="implement")
        blocked = self.execute(from_step="implement", reason="沿用原规则")
        self.assertEqual(blocked["pause_reason"], "review_blocked")
        self.assertEqual(len(self.calls), 3)
        receipt.write_bytes(original)
        done = self.execute(from_step="implement")
        self.assertEqual(done["status"], "DONE")
        self.assertEqual(self.calls[-2][-1].count("如何处理边界？"), 1)
        self.assertEqual(self.calls[-2][-1].count("沿用原规则"), 1)
        self.assertEqual(self.calls[-1][-1].count("沿用原规则"), 1)

    @patch("src.engine.run_test", passing_suite)
    def test_tampered_receipt_blocks_implement(self):
        # 已记录完整驳回的回执在磁盘上被篡改 -> 安全暂停 review_blocked，不得降级全量或通过
        self._pause_at_covered_rejection()
        rev0 = [e for e in json.loads(self.state_path.read_bytes())["tasks"]["T1"]["history"]
                if e["step"] == "REVIEW"][0]
        (self.folder / rev0["output"]).write_text("被篡改的回执\n" + review_reply("REJECT", "假"),
                                                  encoding="utf-8")
        self.fake.actions = [self.change(self.receipt_rows.replace("row_01", "row_01_fix")), PASS]
        s_tamper = self.execute(from_step="implement")
        self.assertEqual(s_tamper["status"], "PAUSED")
        self.assertEqual(s_tamper["pause_reason"], "review_blocked")

    @patch("src.engine.run_test", passing_suite)
    def test_receipt_removed_during_implement_blocks_test(self):
        # 已记录完整驳回的回执文件缺失 -> 审查阶段安全暂停 review_blocked
        self._pause_at_covered_rejection()
        rev0 = [e for e in json.loads(self.state_path.read_bytes())["tasks"]["T1"]["history"]
                if e["step"] == "REVIEW"][0]

        def edit_and_delete_receipt():
            self.put("a.txt", self.receipt_rows.replace("row_01", "row_01_fix"))
            (self.folder / rev0["output"]).unlink()
            return "impl"

        self.fake.actions = [edit_and_delete_receipt, PASS]
        s_missing = self.execute(from_step="implement")
        self.assertEqual(s_missing["status"], "PAUSED")
        self.assertEqual(s_missing["pause_reason"], "review_blocked")
        self.assertEqual(sum(e["step"] == "TEST" for e in s_missing["tasks"]["T1"]["history"]), 1)

    @patch("src.engine.run_test", passing_suite)
    def test_missing_rejected_baseline_blocks_implement(self):
        # 已记录完整驳回的快照缺失/不匹配 -> 安全暂停 review_blocked
        self._pause_at_covered_rejection()
        state = json.loads(self.state_path.read_bytes())
        missing_tree = "0" * 40
        state["tasks"]["T1"]["last_rejected_tree"] = missing_tree
        for ev in state["tasks"]["T1"]["history"]:
            if ev["step"] == "REVIEW":
                ev["tree"] = missing_tree
        self.state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        self.fake.actions = [self.change(self.receipt_rows.replace("row_01", "row_01_fix")), PASS]
        s_bad_tree = self.execute(from_step="implement")
        self.assertEqual(s_bad_tree["status"], "PAUSED")
        self.assertEqual(s_bad_tree["pause_reason"], "review_blocked")

    @patch("src.engine.run_test", passing_suite)
    def test_invalid_task_start_blocks_review(self):
        # 任务起点 tree_pre 损坏/缺失 -> 审查阶段安全暂停 review_blocked
        self.configure(budget=0)
        self.init()
        self.fake.actions = [self.change(self.receipt_rows), review_reply("BLOCKED", "先停", coverage="NONE")]
        self.assertEqual(self.execute()["pause_reason"], "review_blocked")
        state = json.loads(self.state_path.read_bytes())
        state["tasks"]["T1"]["tree_pre"] = "0" * 40
        self.state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        self.fake.actions = [PASS]
        s_bad_start = self.execute(from_step="review")
        self.assertEqual(s_bad_start["status"], "PAUSED")
        self.assertEqual(s_bad_start["pause_reason"], "review_blocked")

    @patch("src.engine.run_test", passing_suite)
    def test_parse_failure_keeps_original_rejection(self):
        # 后来坏格式回执覆盖 last_review 时，仍使用已记录的基准驳回原文，不借用坏格式 last_review
        self.configure(budget=3)
        self.init()
        self.fake.actions = [
            self.change(self.receipt_rows),
            "合法基准驳回_UNIQUE\n" + review_reply("REJECT", "驳回"),
            self.change(self.receipt_rows.replace("row_02", "row_02_fix")),
            "坏格式回执_NO_VERDICT",
        ]
        s_parse = self.execute()
        self.assertEqual(s_parse["pause_reason"], "verdict_parse_failed")
        self.fake.actions = [
            self.change(self.receipt_rows.replace("row_02", "row_02_fix").replace("row_03", "row_03_fix")),
            review_reply("PASS", "通过"),
        ]
        s_ok = self.execute(from_step="implement")
        self.assertEqual(s_ok["status"], "DONE")
        last_prompt = self.calls[-1][3]
        self.assertIn("合法基准驳回_UNIQUE", last_prompt)
        self.assertNotIn("坏格式回执_NO_VERDICT", last_prompt)

    def test_incremental_review_agy_materials_isolation_collision_and_mutation(self):
        self.put("a.txt", "init_a\n")
        self.put("auto.lock", "lock_init\n")
        # 预置同名项目文件，验证引擎独占不冲突子目录不会撞名覆盖
        self.put(".wb_review_materials", "project_owned_file\n")
        self.commit()
        big_a = "\n".join(f"agy_line_{i:02d}" for i in range(45)) + "\n"
        (self.home / "config.local.toml").write_text(
            '[roles.review]\nrunner = "agy_cli"\nmodel = "gemini-4-neon-medium"\n',
            encoding="utf-8",
        )
        self.configure(budget=3)
        self.init()

        observed = []

        class InspectAgyRunner:
            def __init__(self, outer):
                self.outer = outer
                self.step_calls = 0

            def factory(self, name, config):
                self.name = name
                return self

            def run(self, prompt, workdir, output_file, model, timeout_sec, step):
                self.outer.calls.append((step, self.name, model, prompt))
                if step == "IMPLEMENT":
                    action = self.outer.fake.actions.pop(0)
                    text = action() if callable(action) else action
                    output_file.write_text(text + "\n" + impl_reply(), encoding="utf-8")
                    return RunResult("OK", 0, output_file, 0.1)
                self.step_calls += 1
                if self.step_calls == 1:
                    output_file.write_text("首轮驳回\n" + review_reply("REJECT", "需改"),
                                           encoding="utf-8")
                    return RunResult("OK", 0, output_file, 0.1)
                # 增量审查：核验独立副本、独占不冲突资料目录、受范围约束累计差异、真实仓库无写入
                mat_dirs = [p for p in workdir.iterdir()
                            if p.is_dir() and p.name.startswith(".wb_review_materials")]
                info = {
                    "workdir": workdir,
                    "has_git": (workdir / ".git").exists(),
                    "project_file": (workdir / ".wb_review_materials").read_text(encoding="utf-8"),
                    "mat_dirs": [p.name for p in mat_dirs],
                    "real_repo_mat_dirs": [p.name for p in self.outer.root.iterdir()
                                           if p.is_dir() and p.name.startswith(".wb_review_materials")],
                }
                if mat_dirs:
                    mdir = mat_dirs[0]
                    info["manifest"] = json.loads((mdir / "manifest.json").read_text(encoding="utf-8"))
                    info["cum_changes"] = (mdir / "cumulative_changes.txt").read_text(encoding="utf-8")
                    info["cum_diff"] = (mdir / "cumulative_diff.patch").read_text(encoding="utf-8")
                    info["cum_stat"] = (mdir / "cumulative_generated.stat").read_text(encoding="utf-8")
                    if self.step_calls == 2:
                        # 第二次审查（首次增量）故意篡改资料目录内文件，应触发 review_mutated_workspace
                        (mdir / "cumulative_diff.patch").write_text("tampered", encoding="utf-8")
                observed.append(info)
                output_file.write_text(review_reply("PASS", "声称通过"), encoding="utf-8")
                return RunResult("OK", 0, output_file, 0.1)

        inspector = InspectAgyRunner(self)

        def r1_edit():
            self.put("a.txt", big_a)
            self.put("auto.lock", "lock_v1\n")
            return "r1"

        def r2_edit():
            self.put("a.txt", big_a.replace("agy_line_04", "agy_line_04_fixed"))
            return "r2"

        self.fake.actions = [r1_edit, r2_edit]
        s1 = Engine(self.engine, inspector.factory, home=self.home).execute(self.rid)
        self.assertEqual(s1["status"], "PAUSED")
        self.assertEqual(s1["pause_reason"], "review_mutated_workspace")
        self.assertEqual(len(observed), 1)
        info = observed[0]
        self.assertNotEqual(info["workdir"].resolve(), self.root.resolve())
        self.assertFalse(info["has_git"])
        self.assertEqual(info["project_file"], "project_owned_file\n")
        self.assertEqual(len(info["mat_dirs"]), 1)
        self.assertNotEqual(info["mat_dirs"][0], ".wb_review_materials")
        self.assertEqual(info["real_repo_mat_dirs"], [])
        self.assertIn("a.txt", info["cum_changes"])
        self.assertIn("agy_line_04_fixed", info["cum_diff"])
        self.assertNotIn("diff --git a/auto.lock", info["cum_diff"])
        self.assertIn("auto.lock", info["cum_stat"])
        self.assertEqual(info["manifest"]["mode"], "incremental")
        # 提示词指向隔离资料目录，不泄露运行目录路径
        inc_prompt = self.calls[-1][3]
        self.assertIn(info["mat_dirs"][0], inc_prompt)
        self.assertIn("manifest.json", inc_prompt)
        self.assertNotIn(str(self.folder), inc_prompt)

        # 未篡改副本时通过（注意 from_step=review 对同版本会显式全量，这里通过再改 1 行测增量正常通过）
        self.fake.actions = [self.change(big_a.replace("agy_line_04", "agy_line_04_fixed").replace(
            "agy_line_05", "agy_line_05_fixed"))]
        # 暂停在 review_mutated_workspace 时仅允许 from_step=review，先验证直接重审通过
        s2 = Engine(self.engine, inspector.factory, home=self.home).execute(self.rid, from_step="review")
        self.assertEqual(s2["status"], "DONE")

    @patch("src.engine.run_test", passing_suite)
    def test_c2_folded_requires_coverage(self):
        self.configure(limit=40000)
        self.init(dict(self.task, allowed_files=["big.json"]))
        self.fake.actions = [self.change(json.dumps(["x" * 100] * 420), "big.json"), review_reply(coverage="NONE")]
        s = self.execute()
        self.assertEqual(s["pause_reason"], "review_blocked")
        self.assertEqual(s["status"], "PAUSED")
        self.assertEqual([call[0] for call in self.calls], ["IMPLEMENT", "REVIEW"])
        review = s["tasks"]["T1"]["history"][-1]
        self.assertEqual(review["step"], "REVIEW")
        self.assertEqual(review["delivery_mode"], "folded")
        self.assertEqual([f["path"] for f in review["folded_files"]], ["big.json"])
        self.assertEqual(review["raw_verdict"], "PASS")
        self.assertEqual(review["verdict"], "BLOCKED")
        self.assertIn("FULL", s["pause_detail"])

    @patch("src.engine.run_test", passing_suite)
    def test_c2_receipt_before_implement(self):
        self.configure(budget=0)
        self.init()
        self.fake.actions = [self.change("one"), review_reply("REJECT", "修复")]
        task = self.execute()["tasks"]["T1"]
        (self.folder / task["last_review"]).write_bytes(b"changed")
        self.fake.actions = [self.change("two"), PASS]
        self.assertEqual(self.execute(from_step="implement")["pause_reason"], "review_blocked")
        self.assertEqual(len(self.calls), 2)

    def test_c2_full_retry_and_approval(self):
        self.configure(budget=2)
        self.init()

        def tamper():
            task = json.loads(self.state_path.read_bytes())["tasks"]["T1"]
            reject = next(e for e in task["history"] if e.get("verdict") == "REJECT")
            (self.folder / reject["output"]).write_bytes(b"changed")
            return PASS

        self.fake.actions = [self.change("one"), review_reply("REJECT", "修复"),
                             self.change("two"), review_reply("BLOCKED", "等待", coverage="NONE"), tamper]
        self.assertEqual(self.execute()["pause_reason"], "review_blocked")
        self.assertEqual(self.execute(from_step="review")["pause_reason"], "review_blocked")
        self.assertEqual(self.execute("approve", reason="核验")["pause_reason"], "review_blocked")

    def test_c2_generated_under_replaced_directory(self):
        from src.git_ops import Repository, Snapshots
        self.put("data.json/auto.lock", "generated_marker\n")
        self.commit()
        start = self.init()["tree_run_start"]
        (self.root / "data.json/auto.lock").unlink()
        (self.root / "data.json").rmdir()
        self.put("data.json", "core\n")
        snap = Snapshots(Repository(self.root), self.folder, 1)
        body, stats = snap.patch(start, snap.snapshot(), ["data.json/auto.lock"])
        self.assertIn(b"+core", body)
        self.assertIn(b"auto.lock", stats)
        self.assertNotIn(b"generated_marker", body)

    def test_result_file_init_timing_and_final_closing_recovery(self):
        import subprocess
        from src import report
        from src.lock import request_key_hash

        # 1) 起始树已存在 result_file 时，init 在建起点快照后即拒绝，早于 request 绑定和 READY，
        #    失败不占请求号或仓库锁，也不留下可执行运行。
        self.put("out/result.json", '{"old": true}\n')
        self.commit()
        task_with_result = dict(self.task, allowed_files=["a.txt", "out/result.json"])
        draft_path = self.draft
        draft_path.write_text(json.dumps({
            "schema_version": "1",
            "project": "demo",
            "title": "结果交付测试",
            "global_constraints": ["仅使用合成数据"],
            "result_file": "out/result.json",
            "tasks": [task_with_result],
        }, ensure_ascii=False), encoding="utf-8")

        req_id = "Req-ExistingResult-01"
        eng = Engine(self.engine, self.fake.factory, home=self.home)
        with self.assertRaisesRegex(ValueError, "起始快照已存在"):
            eng.init(draft_path, request_id=req_id)
        self.assertFalse((self.root / ".git/wb.lock").exists())
        self.assertFalse((self.home / "requests" / f"{request_key_hash('demo', req_id)}.json").exists())
        self.assertFalse((eng.folder / "state.json").exists())
        refs = subprocess.check_output(["git", "-C", str(self.root), "for-each-ref", "refs/wb/"]).decode()
        self.assertEqual(refs.strip(), "")

        # 移除已有结果文件并提交后，同一 request_id 可正常初始化并执行
        (self.root / "out/result.json").unlink()
        (self.root / "out").rmdir()
        self.commit()
        s0 = eng.init(draft_path, request_id=req_id)
        self.rid = s0["run_id"]
        self.folder = self.home / "runs" / self.rid
        self.state_path = self.folder / "state.json"
        self.assertEqual(s0["result_file"], "out/result.json")
        self.assertNotIn("delivery", s0)

        def write_result():
            self.put("a.txt", "done\n")
            self.put("out/result.json", json.dumps({"ok": True, "count": 2, "tag": "FROZEN_ONLY_SENTINEL"}, ensure_ascii=False))
            return "ok"

        # 2) 模拟 FINAL 写入 closing="DONE" 后、追加 history.jsonl 前崩溃 -> 恢复时清理 delivery 并重跑 FINAL
        self.fake.actions = [write_result, PASS]
        with patch.object(report, "append_once", side_effect=RuntimeError("crash before history")):
            with self.assertRaisesRegex(RuntimeError, "crash before history"):
                self.execute()
        crashed = json.loads(self.state_path.read_bytes())
        self.assertEqual(crashed["closing"], "DONE")
        self.assertEqual(crashed["delivery"]["payload"], {"ok": True, "count": 2, "tag": "FROZEN_ONLY_SENTINEL"})

        # 恢复时模拟写 history.jsonl 后、最终置 status=DONE 前再次中断 -> 再次恢复直接补收尾且保留 delivery
        orig_save = Engine.save
        calls = {"n": 0}

        def fail_final_save(inst):
            calls["n"] += 1
            if inst.s.get("status") == "DONE":
                raise RuntimeError("crash after history")
            return orig_save(inst)

        with patch.object(Engine, "save", fail_final_save):
            with self.assertRaisesRegex(RuntimeError, "crash after history"):
                self.execute()

        # 第二次恢复应直接从 closing="DONE" + history 补齐 DONE 且保留冻结负载
        done = self.execute()
        self.assertEqual(done["status"], "DONE")
        self.assertEqual(done["delivery"]["payload"], {"ok": True, "count": 2, "tag": "FROZEN_ONLY_SENTINEL"})
        self.assertEqual(done["delivery"]["final_tree"], done["final"]["tree"])
        # 确认 history.jsonl 和 summary.md 不包含结果负载内容
        history_text = (self.home / "data/history.jsonl").read_text(encoding="utf-8")
        history_row = json.loads(history_text)
        self.assertNotIn("delivery", history_row)
        self.assertNotIn("result_file", history_row)
        self.assertNotIn("FROZEN_ONLY_SENTINEL", history_text)
        summary_text = (self.folder / "summary.md").read_text(encoding="utf-8")
        self.assertNotIn("FROZEN_ONLY_SENTINEL", summary_text)

    @patch("src.engine.run_test", passing_suite)
    def test_removed_parse_failed_receipt_allows_review_retry(self):
        # verdict_parse_failed 临时回执被移除后，--from review 可正常重审完成，不崩溃且不卡在 RUNNING
        self.init()
        self.fake.actions = [self.change("v1\n"), "not a valid verdict"]
        s1 = self.execute()
        self.assertEqual(s1["pause_reason"], "verdict_parse_failed")
        (self.folder / s1["tasks"]["T1"]["last_review"]).unlink()
        self.fake.actions = [PASS]
        s2 = self.execute(from_step="review")
        self.assertEqual(s2["status"], "DONE")

    @patch("src.engine.run_test", passing_suite)
    def test_binary_large_diff_resumes_with_increased_budget(self):
        # 大代码差异 + 二进制文件超预算时暂停为 diff_too_large，调大 diff_max_bytes 后可直接恢复完成
        self.configure(limit=30000)
        self.init(dict(self.task, allowed_files=["a.txt", "icon.bin"]))

        def write_code_and_bin():
            self.put("a.txt", "code line\n" * 3600)
            (self.root / "icon.bin").write_bytes(b"\x89PNG\x00\x01\x02")
            return "done"

        self.fake.actions = [write_code_and_bin, PASS]
        s_large = self.execute()
        self.assertEqual(s_large["status"], "PAUSED")
        self.assertEqual(s_large["pause_reason"], "diff_too_large")
        self.configure(limit=200000)
        self.assertEqual(self.execute()["status"], "DONE")

    def test_case_result_collision_rejects_init(self):
        # 起始快照已存在大小写不同同路径文件时，wb init 直接拒绝，避免大小写不敏感文件系统静默覆写既有文件
        self.put("out/RESULT.JSON", '{"existing": true}\n')
        self.commit()
        self.draft.write_text(json.dumps({
            "schema_version": "1",
            "project": "demo",
            "title": "大小写结果路径冲突检查",
            "global_constraints": [],
            "result_file": "out/result.json",
            "tasks": [dict(self.task, allowed_files=["a.txt", "out/result.json"])],
        }, ensure_ascii=False), encoding="utf-8")
        eng = Engine(self.engine, self.fake.factory, home=self.home)
        with self.assertRaisesRegex(ValueError, "起始快照已存在"):
            eng.init(self.draft)
        self.assertFalse((self.root / ".git/wb.lock").exists())


class ReviewRuleTests(unittest.TestCase):

    def test_receipt_names_missing_fields(self):
        from src.runners import parse_result

        cases = (
            ("IMPLEMENT", result_block(summary="已实施"), "action"),
            ("IMPLEMENT", result_block(action="DONE"), "summary"),
            ("REVIEW", PASS.replace('"coverage": "FULL", ', ''), "coverage"),
            ("REVIEW", result_block(verdict="PASS", escalate="NONE"), "coverage、evidence、summary"),
        )
        for step, reply, missing in cases:
            with self.subTest(step=step, missing=missing):
                with self.assertRaisesRegex(ValueError, f"缺少字段 {missing}$"):
                    parse_result(reply.encode(), step)
        with self.assertRaisesRegex(ValueError, "summary 必须是非空字符串"):
            parse_result(review_reply(summary="  ").encode(), "REVIEW")

    def test_coverage_and_verdict(self):
        from src.runners import parse_result

        for decision in ("PASS", "REJECT", "BLOCKED"):
            for coverage in ("FULL", "NONE", "PARTIAL", None, 1):
                with self.subTest(decision=decision, coverage=coverage):
                    raw = review_reply(decision, coverage=coverage).encode()
                    if (coverage == "FULL" and decision != "BLOCKED"
                            or coverage == "NONE" and decision != "PASS"):
                        self.assertEqual(parse_result(raw, "REVIEW")["verdict"], decision)
                    else:
                        with self.assertRaises(ValueError):
                            parse_result(raw, "REVIEW")

    def test_implement_prompt_reassesses_previous_fixes_within_scope(self):
        template = (ENGINE_ROOT / "prompts/implement.md").read_text(encoding="utf-8")
        for rule in ("以最终验收结果为目标", "运用第一性原理", "不追求单轮修改量最小",
                     "先复现，再查明根因", "不默认前次修复必须保留", "重新评估修复方向",
                     "在已确认方案和授权范围内合并、简化或替换本任务前次实现",
                     "不覆盖无关既有内容", "不得自行调整方案", "需要人工决定时填 NEED_DECISION"):
            self.assertIn(rule, template)

    def test_review_prompt_checks_root_cause_without_expanding_rejection_criteria(self):
        template = (ENGINE_ROOT / "prompts/review.md").read_text(encoding="utf-8")
        for rule in ("以最终验收结果为目标", "运用第一性原理", "沿实际执行路径核对",
                     "核查是否消除根因", "同一机制下与当前任务相关的其他触发路径",
                     "不得仅凭实现复杂、存在更优设计或未经证实的假设判定阻塞",
                     "复审时对照上次驳回与本轮证据", "有证据表明同类 P0/P1 反复出现，或",
                     "已确认原方案无法满足验收、继续修复必须改变设计或任务划分"):
            self.assertIn(rule, template)

    def test_review_prompt_template_specifies_severity_and_protocol(self):
        real_template = (ENGINE_ROOT / "prompts/review.md").read_text(encoding="utf-8")
        for token in ("P0", "P1", "P2/P3", "BLOCKED", "删除或削弱有效测试必须驳回",
                      "REGRESSION", "DESIGN_RISK", "PASS", "REJECT", "FULL",
                      "<WB_RESULT>", '"summary"', "</WB_RESULT>"):
            self.assertIn(token, real_template)


class ContextTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.engine = base / "engine"
        self.folder = base / "home" / "runs" / "demo"
        self.folder.mkdir(parents=True)
        (self.engine / "prompts").mkdir(parents=True)
        for role in ("implement", "review"):
            (self.engine / f"prompts/{role}.md").write_text("HEADER " + role, encoding="utf-8")
        self.task = dict(id="T1", title="示例任务", goal="实现功能", allowed_files=["a.txt"],
                         acceptance=["新值正确"])
        task = dict(status="PENDING", scope_extra=[], history=[], tested_tree=None, evidence=[])
        self.state = dict(global_constraints=["避免改接口"], task_order=["T1"], tasks={"T1": task})

    def _prompt(self, role):
        from src import context

        return context.build(self.engine, self.folder, role, f"prompts/{role}.md",
                             self.state, self.task, {}, b"", b"", "")[0]

    def test_shared_design_and_decision_rollback(self):
        self.state["design_doc"] = "docs/plan.md"
        self.state["tasks"]["T1"]["history"] = [
            dict(step="DECISION", request="旧请求", override_reason="旧决定"),
            dict(step="REVIEW", verdict="REJECT", summary="已撤销"),
            dict(step="ROLLBACK"),
        ]
        for role in ("implement", "review"):
            prompt = self._prompt(role)
            self.assertIn("docs/plan.md", prompt)
            self.assertNotIn("旧决定", prompt)
            self.assertNotIn("已撤销", prompt)

    def test_review_only_bounded_history_excludes_latest_receipt(self):
        import hashlib

        history = self.state["tasks"]["T1"]["history"]
        for n in range(1, 5):
            history.append(dict(step="REVIEW", verdict="REJECT", seq=n, summary=f"早期问题{n}"))
        history.append(dict(step="REVIEW", verdict="REJECT", seq=5, summary="长摘要\n续行" + "甲" * 5000))
        history.append(dict(step="REVIEW", verdict="BLOCKED", seq=6, summary="旧阻塞"))
        receipt = self.folder / "T1/07_review.md"
        receipt.parent.mkdir()
        receipt.write_bytes(review_reply("REJECT", "最近问题").encode())
        history.append(dict(step="REVIEW", verdict="REJECT", seq=7, summary="最近问题", coverage="FULL",
                            output="T1/07_review.md", output_sha256=hashlib.sha256(receipt.read_bytes()).hexdigest()))
        review = self._prompt("review")
        self.assertNotIn("早期问题1", review)
        self.assertNotIn("早期问题2", review)
        self.assertLess(review.index("早期问题3"), review.index("早期问题4"))
        self.assertIn("长摘要 续行", review)
        self.assertLessEqual(review.count("甲"), 160)
        self.assertNotIn("旧阻塞", review)
        self.assertEqual(review.count("最近问题"), 1)
        self.assertNotIn("长摘要", self._prompt("implement"))

    def test_prompt_puts_evidence_before_patch(self):
        import hashlib
        from src import context

        (self.folder / "passed.log").write_bytes(b"OK\n")
        receipt = self.folder / "T1/01_review.md"
        receipt.parent.mkdir()
        receipt.write_bytes(REJECT.encode())
        rejection = dict(step="REVIEW", seq=1, verdict="REJECT", coverage="NONE",
                         output="T1/01_review.md", output_sha256=hashlib.sha256(receipt.read_bytes()).hexdigest())
        self.state["tasks"]["T1"].update(
            tested_tree="a" * 40, history=[rejection],
            evidence=[{"argv": ["python"], "code": 0, "log": "passed.log"}],
        )

        def build(role):
            return context.build(self.engine, self.folder, role, f"prompts/{role}.md",
                                 self.state, self.task, {"unit": ["python"]},
                                 b"diff --git a/a.txt b/a.txt\n", b"auto.lock | 1 +", "")[0]

        r2_impl = build("implement")
        r2_review = build("review")
        check_evidence_order(self, r2_impl, r2_review)

    def test_failure_log_marker_without_space_keeps_early_cause(self):
        from src import context

        state = self.state
        state["tasks"]["T1"]["failed_log"] = "failed.log"
        for cause in ("ERROR:root:invalid input", "FAIL:missing field"):
            with self.subTest(cause=cause):
                log = f"setup\n{cause}\n" + "progress\n" * 3000 + "exit=1\n"
                (self.folder / "failed.log").write_bytes(log.encode("utf-8"))
                prompt, _ = context.build(self.engine, self.folder, "implement", "prompts/implement.md",
                                          state, self.task, {"unit": ["echo"]}, b"", b"", "")
                excerpt = prompt.split("上次失败日志\n\n", 1)[1].split("\n\n当前差异", 1)[0]
                self.assertEqual(excerpt.splitlines()[0], cause)
                self.assertIn("exit=1", excerpt[-32:])
                self.assertLessEqual(len(excerpt.encode("utf-8")), 20480)

    def test_review_log_prioritizes_test_failure_over_recovered_error(self):
        from src import context

        state = self.state
        state["tasks"]["T1"]["evidence"] = [{
            "argv": ["python", "-m", "unittest"], "code": 0, "log": "passed.log",
            "control": {"code": 1, "log": "control.log", "outcome": "OK"},
        }]
        (self.folder / "passed.log").write_bytes(b"OK\n")
        # 真正的失败位于 4 KiB 尾窗之外，但能完整放入 20 KiB 预算。
        error = "ERROR:root:retry succeeded"
        trace = "Traceback (most recent call last):"
        tail = "n" * 6144 + "\nexit=1\n"
        for earlier, marker in ((error, "FAIL: test_demo"), (trace, "=== FAILURES ==="),
                                (error, trace), (error, "AssertionError: mismatch")):
            with self.subTest(marker=marker):
                noise = earlier + "\n" + "ok\n" * 8100
                failure = f'{marker}\n  File "test_demo.py", line 7\nexpected 1, got 0\nFAILED (failures=1)\n'
                raw = (noise + failure + tail).encode("utf-8")
                (self.folder / "control.log").write_bytes(raw)
                prompt, _ = context.build(self.engine, self.folder, "review", "prompts/review.md",
                                          state, self.task, {"unit": ["python"]}, b"", b"", "")
                control = prompt.split("回归对照（", 1)[1].split("\n\n测试 ", 1)[0]
                excerpt = control.split("\n\n", 2)[2].encode("utf-8")
                self.assertTrue(failure.encode("utf-8") in excerpt)
                self.assertEqual(excerpt, raw[-20480:])

    def test_context_ignores_unverified_last_review(self):
        from src import context

        (self.folder / "review.md").write_text("未经核验的原文", encoding="utf-8")
        (self.folder / "directory").mkdir()
        for role, folded in (("implement", ""), ("review", ""), ("review", "折叠材料")):
            for output in ("review.md", "missing-review.md", "directory"):
                with self.subTest(role=role, folded=folded, output=output):
                    self.state["tasks"]["T1"]["last_review"] = output
                    prompt, _ = context.build(self.engine, self.folder, role, f"prompts/{role}.md",
                                              self.state, self.task, {}, b"", b"", "", folded=folded)
                    self.assertNotIn("未经核验的原文", prompt)
                    self.assertNotIn("上次独立审查", prompt)
                    if folded:
                        self.assertIn(folded, prompt)

    def test_failure_log_contiguous_boundaries_utf8_and_final_logs(self):
        from src import context as ctx

        state = self.state
        task = state["tasks"]["T1"]
        task["tested_tree"] = None

        def build_failed(log_name: str, raw_bytes: bytes) -> str:
            (self.folder / log_name).write_bytes(raw_bytes)
            task["failed_log"] = log_name
            prompt, _ = ctx.build(self.engine, self.folder, "implement", "prompts/implement.md",
                                  state, self.task, {"unit": ["echo"]}, b"", b"", "")
            return prompt.split("上次失败日志\n\n", 1)[1].split("\n\n当前差异", 1)[0]

        # 1) 恰好等于 20480 字节的有效 UTF-8 日志：完全原样，保留 \r\n 与长单行
        prefix = ("头行\r\n" + "X" * 1300 + "\n").encode("utf-8")
        exact_raw = prefix + b"a" * (20480 - len(prefix) - len("\r\nTAIL_EXACT".encode("utf-8"))) + b"\r\nTAIL_EXACT"
        self.assertEqual(len(exact_raw), 20480)
        exact_out = build_failed("exact.log", exact_raw)
        self.assertEqual(exact_out, exact_raw.decode("utf-8"))

        # 2) 无失败标记且超限 + 多字节 UTF-8 边界：从字符边界向内收，无 U+FFFD，保留末尾
        no_marker_raw = ("汉" * 7000 + "\nPLAIN_END_CAUSE\nexit=1\n").encode("utf-8")
        self.assertGreater(len(no_marker_raw), 20480)
        no_marker_out = build_failed("nomarker.log", no_marker_raw)
        self.assertLessEqual(len(no_marker_out.encode("utf-8")), 20480)
        self.assertNotIn("\ufffd", no_marker_out)
        self.assertIn("PLAIN_END_CAUSE", no_marker_out)
        self.assertIn("exit=1", no_marker_out)
        self.assertNotIn("省略", no_marker_out)

        # 3) 失败起点已在最后 20480 字节尾窗内：直接连续尾窗，不插入省略标记
        in_tail_raw = (
            ("PRE_" + "a" * 50 + "\n") * 400
            + "Traceback (most recent call last):\n"
            + "  File \"m.py\", line 3\n"
            + "RuntimeError: IN_TAIL_WINDOW\n"
            + ("post\n" * 50)
            + "exit=1\n"
        ).encode("utf-8")
        self.assertGreater(len(in_tail_raw), 20480)
        in_tail_out = build_failed("intail.log", in_tail_raw)
        self.assertLessEqual(len(in_tail_out.encode("utf-8")), 20480)
        self.assertIn("Traceback (most recent call last):", in_tail_out)
        self.assertIn("IN_TAIL_WINDOW", in_tail_out)
        self.assertIn("exit=1", in_tail_out)
        self.assertNotIn("省略", in_tail_out)

        # 4) 早期起点 + 多字节边界（3字节中文与4字节表情）+ 真实末尾：不切坏字符、不重叠、不超限
        early_utf8_raw = (
            "intro\n"
            + "=== FAILURES ===\n"
            + "EARLY_PYTEST_CAUSE\n"
            + ("中🎉" * 4500) + "\n"
            + "TAIL_UTF8_CAUSE\nexit=1\n"
        ).encode("utf-8")
        self.assertGreater(len(early_utf8_raw), 20480)
        early_utf8_out = build_failed("early_utf8.log", early_utf8_raw)
        self.assertLessEqual(len(early_utf8_out.encode("utf-8")), 20480)
        self.assertNotIn("\ufffd", early_utf8_out)
        self.assertIn("EARLY_PYTEST_CAUSE", early_utf8_out)
        self.assertIn("TAIL_UTF8_CAUSE", early_utf8_out)
        self.assertIn("省略", early_utf8_out)
        self.assertLess(early_utf8_out.index("EARLY_PYTEST_CAUSE"),
                        early_utf8_out.index("TAIL_UTF8_CAUSE"))

        # 5) 含异常字节且原始字节恰好 20480：替换后不得突破 20480 UTF-8 预算
        bad_bytes_raw = b"\xff" * 100 + b"a" * (20480 - 110) + b"TAIL_BAD\n\n"
        self.assertEqual(len(bad_bytes_raw), 20480)
        bad_out = build_failed("bad_bytes.log", bad_bytes_raw)
        self.assertLessEqual(len(bad_out.encode("utf-8")), 20480)
        self.assertIn("TAIL_BAD", bad_out)

        # 6) 最终回归记录 final_logs 沿用同一逻辑
        final_log_raw = (
            "AssertionError: " + "Q" * 700 + "FINAL_LONG_MID" + "W" * 700 + "\n"
            + ("FINAL_NOISE_" + "n" * 40 + "\n") * 600
            + "FINAL_TAIL_EXIT\nexit=1\n"
        ).encode("utf-8")
        (self.folder / "final_reg.log").write_bytes(final_log_raw)
        task.pop("failed_log", None)
        spec_with_final = dict(self.task, final_logs=["final_reg.log"])
        prompt_final, _ = ctx.build(self.engine, self.folder, "implement", "prompts/implement.md",
                                    state, spec_with_final, {"unit": ["echo"]}, b"", b"", "")
        final_section = prompt_final.split("最终回归记录 final_reg.log\n\n", 1)[1].split("\n\n当前差异", 1)[0]
        self.assertLessEqual(len(final_section.encode("utf-8")), 20480)
        self.assertIn("FINAL_LONG_MID", final_section)
        self.assertIn("FINAL_TAIL_EXIT", final_section)
        self.assertLess(final_section.index("FINAL_LONG_MID"),
                        final_section.index("FINAL_TAIL_EXIT"))
