import argparse
import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from .config import ENGINE_ROOT, load_config, validate_tasks
from .engine import Engine, TERMINAL, TRANSITIONS, read_state
from .lock import Busy
from .models import Reason as R
from .report import statistics
from .runners import make_runner


def commands(s):
    rid = s["run_id"]
    base = f"wb run {rid}"
    if s["status"] in TERMINAL:
        return []
    why = s["pause_reason"]
    if s["in_flight"] and why != R.INTERRUPTED:
        return [f"wb status {rid}", base]
    if why == R.INTERRUPTED:
        return [base + ' --reason "已确认原外部进程停止"']
    if why == R.ROLLBACK:
        recovery = s["recovery"]
        cmd = f"wb abort {rid} --rollback" if recovery["abort"] else (
            f"wb rollback {rid}" + (" --to-start" if recovery["to_start"] else ""))
        return [cmd, f"wb abort {rid}"]
    choices = TRANSITIONS.get(why, ("resume", "switch"))
    result = []
    for choice in choices:
        if choice == "resume":
            result.append(base)
        elif choice == "switch":
            if s["current_step"] in ("IMPLEMENT", "REVIEW"):
                result.append(base + " --runner <runner> [--model <model>]")
        elif choice == "approve":
            t = s["tasks"][s["task_order"][s["current_task_index"]]]
            if t["tested_tree"] or why == R.NO_CHANGES:
                result.append(f'wb approve {rid} --reason "<理由>"')
        elif choice == "override":
            result.append(base + ' --allow-scope-override --reason "<理由>"')
        else:
            result.append(base + " --from " + choice)
    if why not in (R.HEAD, R.INDEX, R.LARGE):
        result.extend([f"wb rollback {rid}", f"wb rollback {rid} --to-start",
                       f"wb abort {rid} --rollback"])
    return result + [f"wb abort {rid}"]


class Progress:
    """将 Engine 进度事件格式化为精简单行输出。"""

    def __init__(self, stream=None, clock=None):
        self.stream = stream
        self.clock = clock or (lambda: datetime.now().strftime("%H:%M:%S"))
        self.open = False

    def _write(self, text):
        out = sys.stdout if self.stream is None else self.stream
        out.write(text)
        out.flush()

    def _fmt_sec(self, sec):
        return f"{sec:.1f}s" if sec < 10 else f"{round(sec)}s"

    def _step_label(self, e):
        step = e["step"]
        prefix = f"r{e['round']} " if e.get("round") is not None else ""
        if step in ("TEST", "CONTROL", "FINAL"):
            name = "TEST" if step == "FINAL" else step
            return f"{prefix}{name} {e['suite']}"
        target = e.get("runner") or ""
        if e.get("model"):
            target = f"{target}/{e['model']}" if target else e["model"]
        return f"{prefix}{step} {target}".rstrip()

    def close(self):
        if self.open:
            self._write("\n")
            self.open = False

    def __call__(self, e):
        kind = e["kind"]
        ts = self.clock()
        if kind == "task_start":
            self.close()
            self._write(f"{ts} [{e['index']}/{e['total']}] {e['task']} {e['title']}\n")
        elif kind == "final_start":
            self.close()
            self._write(f"{ts} FINAL\n")
        elif kind == "step_start":
            self.close()
            self._write(f"{ts}   {self._step_label(e)} ... ")
            self.open = True
        elif kind == "step_end":
            status = e["status"]
            sec = e.get("duration_sec")
            tail = status if (status == "WAITING_MANUAL" and not sec) else (
                f"{status} ({self._fmt_sec(sec)})" if sec is not None else status)
            if self.open:
                self._write(f"{tail}\n")
                self.open = False
            else:
                self._write(f"{ts}   {self._step_label(e)} ... {tail}\n")
        elif kind == "paused":
            if self.open:
                self._write(f"PAUSED ({e['reason']})\n")
                self.open = False


def show(s):
    print(s["run_id"], s["project"], s["workspace"], s["status"], s["current_step"])
    if s["current_step"] != "FINAL":
        key = s["task_order"][s["current_task_index"]]
        t = s["tasks"][key]
        print(key, t["title"], "轮次", t["round"])
    else:
        t = s["final"]
    if s["pause_detail"]:
        print(s["pause_reason"], s["pause_detail"])
    lock = Path(s["git_common_dir"]) / "wb.lock"
    print("仓库锁", lock, "存在" if lock.is_file() else "缺失或已释放")
    if s["manual_pending"]:
        pending = s["manual_pending"]
        print("人工交接包", pending.get("packet", pending["output"]))
    if t["history"]:
        event = t["history"][-1]
        print("最近记录", event.get("output") or event.get("tests") or event["step"])
    print("\n".join(commands(s)))


def parser():
    p = argparse.ArgumentParser(prog="wb")
    subs = p.add_subparsers(dest="action", required=True)
    subs.add_parser("schema")
    subs.add_parser("validate").add_argument("file", type=Path)
    init = subs.add_parser("init")
    init.add_argument("--tasks", type=Path, required=True)
    init.add_argument("--allow-dirty", action="store_true")
    run = subs.add_parser("run")
    run.add_argument("rid")
    run.add_argument("--from", dest="from_step", choices=["implement", "test", "review"])
    run.add_argument("--model")
    run.add_argument("--runner")
    run.add_argument("--profile", help="首次启动时为本次运行绑定实施和审查角色")
    run.add_argument("--reason")
    run.add_argument("--allow-scope-override", action="store_true")
    approve = subs.add_parser("approve")
    approve.add_argument("rid")
    approve.add_argument("--reason", required=True)
    rollback = subs.add_parser("rollback")
    rollback.add_argument("rid")
    rollback.add_argument("--to-start", action="store_true")
    abort = subs.add_parser("abort")
    abort.add_argument("rid")
    abort.add_argument("--rollback", action="store_true")
    subs.add_parser("status").add_argument("rid", nargs="?")
    subs.add_parser("stats").add_argument("--project")
    return p


def main(argv=None, *, root=ENGINE_ROOT, factory=None):
    try:
        args = vars(parser().parse_args(argv))
    except SystemExit as exc:
        return 1 if exc.code else 0
    action = args.pop("action")
    progress = Progress() if action == "run" else None
    engine = Engine(root, factory or make_runner, on_progress=progress)
    try:
        if action == "schema":
            sys.stdout.write((root / "schema/tasks.v1.schema.json").read_text(encoding="utf-8"))
        elif action == "validate":
            load_config(root)
            project, plan = validate_tasks(args["file"].resolve(), root)
            print(project.name, project.workspace, len(plan.tasks), "项任务校验通过")
        elif action == "init":
            s = engine.init(args["tasks"].resolve(), args["allow_dirty"])
            print(s["run_id"], s["workspace"], "允许脏起点" if s["allow_dirty"] else "已检查工作区")
            print("wb run", s["run_id"])
        elif action == "status":
            if args["rid"]:
                show(read_state(root, args["rid"]))
            else:
                for path in sorted((root / "runs").glob("*/state.json")):
                    s = read_state(root, path.parent.name)
                    if s["status"] not in TERMINAL:
                        show(s)
        elif action == "stats":
            print(json.dumps(statistics(root, args["project"]), ensure_ascii=False, indent=2))
        else:
            s = engine.execute(args.pop("rid"), action, **args)
            if progress is not None:
                progress.close()
            show(s)
            return {"PAUSED": 2, "WAITING_MANUAL": 3}.get(s["status"], 0)
    except (ValueError, OSError, Busy, subprocess.SubprocessError) as exc:
        if progress is not None:
            progress.close()
        print(f"wb 错误 {exc}", file=sys.stderr)
        if isinstance(exc, subprocess.CalledProcessError) and exc.stderr:
            print(exc.stderr.decode("utf-8", "replace"), file=sys.stderr)
        return 1
    finally:
        if progress is not None:
            progress.close()
    return 0
