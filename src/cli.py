import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

from .config import ENGINE_ROOT, load_config, resolve_home, validate_tasks
from .engine import Engine, TERMINAL, TRANSITIONS, read_state
from .lock import Busy, RepoLock
from .models import Reason as R
from .report import statistics
from .runners import make_runner
from .ui import (BOLD, CYAN, DIM, GREEN, Progress, RED, RESET, YELLOW,
                 can_encode, detect_interactive, display_width, format_duration)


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
            if s["current_step"] != "FINAL":
                t = s["tasks"][s["task_order"][s["current_task_index"]]]
                if t.get("tested_tree") or why == R.NO_CHANGES:
                    result.append(f'wb approve {rid} --reason "<理由>"')
        elif choice == "override":
            result.append(base + ' --allow-scope-override --reason "<理由>"')
        elif choice == "review":
            if s["current_step"] != "FINAL":
                t = s["tasks"][s["task_order"][s["current_task_index"]]]
                # 无有效测试凭证且已有 --from test 可选时，省略必然折返重测的 --from review。
                if t.get("tested_tree") or "test" not in choices:
                    result.append(base + " --from review")
            else:
                result.append(base + " --from review")
        else:
            result.append(base + " --from " + choice)
    if why not in (R.HEAD, R.INDEX, R.LARGE):
        result.extend([f"wb rollback {rid}", f"wb rollback {rid} --to-start",
                       f"wb abort {rid} --rollback"])
    return result + [f"wb abort {rid}"]


def _status_color(status):
    if status == "DONE":
        return GREEN
    if status in ("PAUSED", "ABORTED"):
        return YELLOW
    if status in ("WAITING_MANUAL", "READY", "RUNNING"):
        return CYAN
    return ""


def _control_outcome(control, event):
    if outcome := control.get("outcome"):
        return outcome
    if event.get("result") == "OK":
        return "OK"
    code = control.get("code")
    if code == "timeout":
        return "TIMEOUT"
    if code == 0:
        return "NOT_REPRODUCED"
    return "INCONCLUSIVE"


def _control_base_label(control):
    if control.get("base_kind") == "previous_reject":
        seq = control.get("base_review_seq")
        return f"基准:驳回#{seq}" if seq is not None else "基准:上次驳回"
    return "基准:起点"


def _abs_path(run_dir, rel):
    path = Path(rel)
    return str(path if path.is_absolute() else (run_dir / path))


def _recovery_hint(s, t):
    if s["status"] != "PAUSED" or s["current_step"] == "FINAL":
        return None
    why = s["pause_reason"]
    last = t["history"][-1] if t["history"] else None
    has_control = bool(last and last["step"] == "TEST"
                       and any(item.get("control") for item in last.get("tests", [])))
    if why == R.REVIEW_BLOCKED and not t.get("tested_tree"):
        if has_control:
            return "当前测试凭证已失效，需先排查对照原因并修改代码或测试后再重测；直接重测或重审会重复同一对照。"
        return "当前缺少有效测试凭证，需先修改或重新测试后再送审。"
    if why == R.REVIEW_MUTATED and not t.get("tested_tree"):
        return "审查期间现场已变化，执行 --from review 将先重测再重审。"
    return None


def _evidence_rows(s, t, run_dir, interactive):
    def tag(text, color):
        return f"{color}{text}{RESET}" if interactive and color else text

    rows = []
    if not t["history"]:
        return rows
    event = t["history"][-1]
    if tests := event.get("tests"):
        entries = []
        for item in tests:
            if item.get("before") is not None and item.get("after") is not None and item["before"] != item["after"]:
                t_status = "MUTATED"
            elif item["code"] == 0:
                t_status = "OK"
            elif item["code"] == "timeout":
                t_status = "TIMEOUT"
            else:
                t_status = "FAIL"
            t_color = GREEN if t_status == "OK" else RED
            entries.append(("测试", t_status, t_color, item["code"],
                            format_duration(item["duration_sec"]), "", _abs_path(run_dir, item["log"])))
            if control := item.get("control"):
                c_status = _control_outcome(control, event)
                c_color = GREEN if c_status == "OK" else YELLOW
                entries.append(("对照", c_status, c_color, control["code"],
                                format_duration(control["duration_sec"]),
                                _control_base_label(control), _abs_path(run_dir, control["log"])))
        status_w = max(len(e[1]) for e in entries)
        code_w = max(len(f"exit={e[3]}") for e in entries)
        dur_w = max(len(e[4]) for e in entries)
        for label, status, color, code, dur, extra, path in entries:
            code_part = f"exit={code}".ljust(code_w)
            tail = f"{extra}  {path}" if extra else path
            rows.append((label, f"{tag(status.ljust(status_w), color)}  {code_part}  {dur.ljust(dur_w)}  {tail}"))
    elif event["step"] == "REVIEW":
        verdict = event.get("verdict") or event.get("result") or "REVIEW"
        v_color = GREEN if verdict == "PASS" else (RED if verdict in ("REJECT", "FAILED") else YELLOW)
        parts = [tag(verdict, v_color)]
        if event.get("duration_sec"):
            parts.append(format_duration(event["duration_sec"]))
        if event.get("output"):
            parts.append(_abs_path(run_dir, event["output"]))
        rows.append(("审查", "  ".join(parts)))
        if event.get("summary") and event["summary"] != s.get("pause_detail"):
            rows.append(("摘要", event["summary"]))
    elif event["step"] == "IMPLEMENT":
        res = event.get("result") or "IMPLEMENT"
        r_color = GREEN if res == "OK" else (CYAN if res == "WAITING_MANUAL" else RED)
        parts = [tag(res, r_color)]
        if event.get("duration_sec"):
            parts.append(format_duration(event["duration_sec"]))
        if event.get("output"):
            parts.append(_abs_path(run_dir, event["output"]))
        rows.append(("实施", "  ".join(parts)))
    else:
        parts = [event["step"]]
        if event.get("result"):
            parts.append(event["result"])
        if event.get("override_reason"):
            parts.append(event["override_reason"])
        rows.append(("记录", " ".join(parts)))
    if (s["current_step"] != "FINAL" and event["step"] != "REVIEW"
            and s["pause_reason"] == R.REVIEW_BLOCKED and t.get("last_review")):
        rows.append(("审查", _abs_path(run_dir, t["last_review"])))
    return rows


def _lock_status(s, data_home: Path):
    expected = s["status"] not in TERMINAL
    run_dir = data_home / "runs" / s["run_id"]
    repo_lock = RepoLock(Path(s["git_common_dir"]), run_dir, Path(s["workspace"]))
    if not repo_lock.path.is_file():
        return repo_lock.path, ("缺失", True) if expected else ("已释放", False)
    try:
        owner = repo_lock.owner()
    except Busy:
        return repo_lock.path, ("异常", True)
    try:
        repo_lock.check_owner()
    except Busy:
        same_home = owner["engine"] == repo_lock.identity["engine"]
        same_run = same_home and owner["run_id"] == repo_lock.identity["run_id"]
        if same_run:
            holder = f"其他工作区 {owner['workspace']}"
        elif same_home:
            holder = owner["run_id"]
        else:
            holder = f"{owner['engine']} {owner['run_id']}"
        if expected:
            return repo_lock.path, (f"已被 {holder} 占用", True)
        return repo_lock.path, (f"已释放，当前由 {holder} 占用", False)
    return repo_lock.path, ("存在", False) if expected else ("残留", True)


def show(s, *, home: Path | None = None, show_lock=False, stream=None):
    out = sys.stdout if stream is None else stream
    interactive = detect_interactive(out)
    unicode_sep = can_encode(out, ("─", "·"))
    sep = " · " if unicode_sep else " | "
    data_home = resolve_home(home)
    run_dir = data_home / "runs" / s["run_id"]

    def row(label, value):
        pad = " " * max(6 - display_width(label), 1)
        return f"{DIM}{label}{RESET}{pad}{value}" if interactive else f"{label}{pad}{value}"

    if interactive and unicode_sep:
        color = _status_color(s["status"])
        plain_head = f"── {s['status']} · {s['current_step']} "
        width = min(shutil.get_terminal_size(fallback=(80, 24)).columns - 1, 64)
        fill = max(width - display_width(plain_head), 2)
        header = (f"{DIM}──{RESET} {BOLD}{color}{s['status']}{RESET}"
                  f"{DIM} · {RESET}{BOLD}{s['current_step']}{RESET} {DIM}{'─' * fill}{RESET}")
    else:
        header = f"-- {s['status']} / {s['current_step']} --"

    lines = [header, row("运行", sep.join([s["run_id"], s["project"], s["workspace"]]))]
    if s["current_step"] != "FINAL":
        idx = s["current_task_index"]
        key = s["task_order"][idx]
        t = s["tasks"][key]
        cfg = s.get("project_config") or {}
        if "max_revisions" in cfg:
            max_rounds = 1 + cfg["max_revisions"] + t.get("extra_rounds", 0)
            round_text = f"第 {t['round']}/{max_rounds} 轮"
        else:
            round_text = f"第 {t['round']} 轮"
        lines.append(row("任务", f"[{idx + 1}/{len(s['task_order'])}] {key} {t['title']}{sep}{round_text}"))
    else:
        t = s["final"]
    if s["pause_detail"]:
        lines.append(row("原因", f"{s['pause_reason']}{sep}{s['pause_detail']}"))
    lock, (state_text, lock_abnormal) = _lock_status(s, data_home)
    if show_lock or lock_abnormal:
        if lock_abnormal:
            badge = f"{YELLOW}({state_text}){RESET}" if interactive else f"({state_text})"
        else:
            badge = f"{DIM}({state_text}){RESET}" if interactive else f"({state_text})"
        lines.append(row("锁", f"{lock} {badge}"))
    if s["manual_pending"]:
        pending = s["manual_pending"]
        lines.append(row("交接", _abs_path(run_dir, pending.get("packet", pending["output"]))))
    for label, value in _evidence_rows(s, t, run_dir, interactive):
        lines.append(row(label, value))

    cmds = commands(s)
    if cmds:
        if s["pause_reason"] == R.ROLLBACK:
            primary, destructive = cmds, []
        else:
            primary = [c for c in cmds if not c.startswith(("wb rollback ", "wb abort "))]
            destructive = [c for c in cmds if c.startswith(("wb rollback ", "wb abort "))]
        hint = _recovery_hint(s, t)
        if primary or hint:
            lines.append("")
            lines.append(f"{BOLD}下一步{RESET}" if interactive else "下一步")
            if hint:
                lines.append(f"  {YELLOW}{hint}{RESET}" if interactive else f"  {hint}")
            lines.extend(f"  {c}" for c in primary)
        if destructive:
            lines.append("")
            lines.append(f"{DIM}回滚或中止{RESET}" if interactive else "回滚或中止")
            lines.extend(f"  {c}" for c in destructive)

    text = "\n".join(lines) + "\n"
    try:
        out.write(text)
    except UnicodeEncodeError:
        encoding = getattr(out, "encoding", None) or "ascii"
        out.write(text.encode(encoding, errors="replace").decode(encoding))
    out.flush()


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


def main(argv=None, *, root: Path = ENGINE_ROOT, home: Path | None = None, factory=None):
    try:
        args = vars(parser().parse_args(argv))
    except SystemExit as exc:
        return 1 if exc.code else 0
    action = args.pop("action")
    root = Path(root)
    data_home = resolve_home(home)
    progress = Progress() if action == "run" else None
    engine = Engine(root, factory or make_runner, on_progress=progress, home=data_home)
    try:
        if action == "schema":
            sys.stdout.write((root / "schema/tasks.v1.schema.json").read_text(encoding="utf-8"))
        elif action == "validate":
            load_config(root, data_home)
            project, plan = validate_tasks(args["file"].resolve(), root, data_home)
            print(project.name, project.workspace, len(plan.tasks), "项任务校验通过")
        elif action == "init":
            s = engine.init(args["tasks"].resolve(), args["allow_dirty"])
            print(s["run_id"], s["workspace"], "允许脏起点" if s["allow_dirty"] else "已检查工作区")
            print("wb run", s["run_id"])
        elif action == "status":
            if args["rid"]:
                show(read_state(data_home, args["rid"]), home=data_home, show_lock=True)
            else:
                shown = False
                for path in sorted((data_home / "runs").glob("*/state.json")):
                    s = read_state(data_home, path.parent.name)
                    if s["status"] not in TERMINAL:
                        if shown:
                            print()
                        show(s, home=data_home, show_lock=True)
                        shown = True
        elif action == "stats":
            print(json.dumps(statistics(data_home, args["project"]), ensure_ascii=False, indent=2))
        else:
            s = engine.execute(args.pop("rid"), action, **args)
            if progress is not None:
                progress.close()
                if progress.has_output:
                    print()
            show(s, home=data_home)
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
