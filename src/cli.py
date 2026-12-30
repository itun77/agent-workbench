import argparse
import contextlib
import errno
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from .config import ENGINE_ROOT, checked_path, load_config, resolve_home, validate_tasks
from .engine import (Engine, RequestConflict, RequestUnavailable, TERMINAL, TRANSITIONS,
                     read_state, validate_request_id)
from .lock import Busy, RepoLock
from .models import Blocked, Reason as R
from .preflight import run_preflight
from .report import run_snapshot, statistics, validate_delivery, validate_plan_utf8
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
        cmd = f'wb abort {rid} --reason "<原因>" --rollback' if recovery["abort"] else (
            f"wb rollback {rid}" + (" --to-start" if recovery["to_start"] else ""))
        return [cmd, f'wb abort {rid} --reason "<原因>"']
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
            suffix = ' --reason "<人工决定>"' if why == R.NEED_DECISION else ""
            result.append(base + " --from " + choice + suffix)
    if why not in (R.HEAD, R.INDEX, R.LARGE):
        result.extend([f"wb rollback {rid}", f"wb rollback {rid} --to-start",
                       f'wb abort {rid} --reason "<原因>" --rollback'])
    return result + [f'wb abort {rid} --reason "<原因>"']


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
        if event.get("summary") and event["summary"] != s.get("pause_detail") and not event.get("design_risk"):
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
    elif s.get("abort_reason"):
        lines.append(row("原因", s["abort_reason"]))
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


RUN_ID_RE = re.compile(r"[0-9]{8}-[0-9]{3,}")
_GIT_OID_RE = re.compile(r"[a-f0-9]{40}|[a-f0-9]{64}")
KNOWN_COMMANDS = frozenset({
    "skill", "schema", "validate", "preflight", "init", "run", "approve", "rollback", "abort", "status", "stats", "result",
})


def _has_json_flag(raw_argv):
    for token in raw_argv:
        if token == "--":
            return False
        if token == "--json":
            return True
    return False


def _wants_help(raw_argv):
    for token in raw_argv:
        if token == "--":
            return False
        if token == "-h" or (token.startswith("--h") and "--help".startswith(token)):
            return True
    return False


@contextlib.contextmanager
def _silence_fd(fd, *, allow_ebadf=False):
    """将指定文件描述符临时重定向到空设备，避免底层写入或子进程继承污染输出。"""
    try:
        saved = os.dup(fd)
    except OSError as exc:
        if allow_ebadf and exc.errno == errno.EBADF:
            yield
            return
        raise
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(devnull, fd)
        finally:
            os.close(devnull)
    except OSError:
        os.close(saved)
        raise
    try:
        yield
    finally:
        try:
            os.dup2(saved, fd)
        finally:
            os.close(saved)


@contextlib.contextmanager
def _silence_stream_writes(stream):
    """屏蔽已预先绑定原 stdout 引用的写入（如提前创建的 logging.StreamHandler）。"""
    patched = []
    targets = [stream]
    buf = getattr(stream, "buffer", None)
    if buf is not None and buf is not stream:
        targets.append(buf)
    for target in targets:
        for attr, noop in (("write", lambda data: len(data)), ("writelines", lambda lines: None)):
            try:
                had_own = hasattr(target, "__dict__") and attr in target.__dict__
                prev = target.__dict__[attr] if had_own else None
                setattr(target, attr, noop)
                patched.append((target, attr, had_own, prev))
            except (AttributeError, TypeError):
                pass
    try:
        yield
    finally:
        for target, attr, had_own, prev in reversed(patched):
            try:
                if had_own:
                    setattr(target, attr, prev)
                else:
                    delattr(target, attr)
            except (AttributeError, TypeError):
                pass


@contextlib.contextmanager
def _isolate_json_stdio(out):
    """在 JSON 模式下隔离 Python 标准流、预绑定流引用与底层 fd 1/2 输出。"""
    for stream in (out, sys.stdout, sys.stderr):
        try:
            stream.flush()
        except (AttributeError, OSError, ValueError):
            pass
    out_fd = None
    try:
        fd = out.fileno()
        if isinstance(fd, int) and fd >= 0:
            out_fd = fd
    except (AttributeError, OSError, ValueError, TypeError):
        pass
    with contextlib.ExitStack() as stack:
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        stack.enter_context(_silence_fd(1, allow_ebadf=(out_fd != 1)))
        stack.enter_context(_silence_fd(2, allow_ebadf=(out_fd != 2)))
        if out_fd is not None and out_fd not in (1, 2):
            stack.enter_context(_silence_fd(out_fd, allow_ebadf=False))
        stack.enter_context(_silence_stream_writes(out))
        try:
            yield
        finally:
            for stream in (out, sys.stdout, sys.stderr):
                try:
                    stream.flush()
                except (AttributeError, OSError, ValueError):
                    pass


def _guess_command(raw_argv):
    for token in raw_argv:
        if token == "--":
            break
        if not token.startswith("-"):
            return token if token in KNOWN_COMMANDS else None
    return None


def _emit_json(stream, command, *, ok, data=None, error=None):
    payload = {
        "version": 1,
        "ok": ok,
        "command": command,
        "data": data if ok else None,
        "error": None if ok else error,
    }
    text = json.dumps(payload, ensure_ascii=False) + "\n"
    encoded = text.encode("utf-8")
    buf = getattr(stream, "buffer", None)
    if buf is not None:
        stream.flush()
        buf.write(encoded)
        buf.flush()
    else:
        stream.write(text)
        stream.flush()


def _emit_json_error(stream, command, code, message):
    _emit_json(stream, command, ok=False, error={"code": code, "message": message})
    return 1


def _classify_run_value_error(exc, args):
    if args.get("profile") is not None and (
            args.get("runner") is not None or args.get("model") is not None or args.get("from_step")):
        return "invalid_arguments", "命令行参数冲突"
    msg = str(exc)
    if (msg.startswith(("未定义角色组合 ", "Runner 未启用 ", "非法模型标识 "))
            or msg.endswith(" 不支持指定模型")
            or msg in ("必须明确说明理由", "此处不接受理由参数")):
        return "invalid_arguments", "命令行参数无效"
    return "invalid_state", "运行状态无效或不允许当前操作"


def _read_original_task_meta(folder: Path, state: dict):
    """核验运行目录中已固化的 tasks.json 与状态哈希，返回原始任务编号顺序和 result_file 声明。"""
    if not isinstance(state, dict):
        raise ValueError("运行状态格式无效")
    expected_sha = state.get("tasks_sha256")
    if not isinstance(expected_sha, str) or not expected_sha:
        raise ValueError("缺少任务单校验哈希")
    tasks_path = checked_path(folder, "tasks.json")
    if not tasks_path.is_file():
        raise ValueError("运行目录缺少原始任务单")
    payload = tasks_path.read_bytes()
    if hashlib.sha256(payload).hexdigest() != expected_sha:
        raise ValueError("已确认的任务单被修改")
    raw = json.loads(payload.decode("utf-8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("tasks"), list):
        raise ValueError("原始任务单格式无效")
    ids = []
    for item in raw["tasks"]:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            raise ValueError("原始任务编号无效")
        ids.append(item["id"])
    result_file = raw.get("result_file")
    if result_file is not None and not isinstance(result_file, str):
        raise ValueError("原始任务单结果文件声明无效")
    return ids, result_file


def _read_original_task_ids(folder: Path, state: dict):
    """核验运行目录中已固化的 tasks.json 与状态哈希，返回原始任务编号顺序。"""
    ids, _ = _read_original_task_meta(folder, state)
    return ids


class _FrozenBytesView:
    """基于单次读取字节串的内存只读输入视图，避免落地临时文件污染工作区。"""

    def __init__(self, data: bytes):
        self._data = bytes(data)

    def read_bytes(self) -> bytes:
        return self._data

    def read_text(self, encoding: str = "utf-8", errors: str = "strict") -> str:
        return self._data.decode(encoding, errors)


def _verify_committed_init_run(
    engine,
    *,
    data_home: Path,
    expected_project: str,
    expected_workspace: Path,
    expected_sha256: str,
    expected_task_ids: list[str],
) -> str | None:
    """核验 init 后置失败时本次新建运行是否已持久化为 READY 且仍持有工作区锁。"""
    try:
        folder = getattr(engine, "folder", None)
        if not isinstance(folder, Path):
            return None
        rid = folder.name
        if not RUN_ID_RE.fullmatch(rid):
            return None
        expected_folder = checked_path(data_home, f"runs/{rid}")
        if folder.resolve() != expected_folder.resolve():
            return None
        if not checked_path(expected_folder, "state.json").is_file():
            return None
        state = read_state(data_home, rid)
        if (state.get("run_id") != rid
                or state.get("project") != expected_project
                or state.get("tasks_sha256") != expected_sha256
                or state.get("ended_at") is not None
                or state.get("closing") is not None
                or state.get("in_flight") is not None
                or state.get("manual_pending") is not None):
            return None
        orig_ids = _read_original_task_ids(expected_folder, state)
        if orig_ids != expected_task_ids:
            return None
        snap = run_snapshot(state, original_task_ids=orig_ids)
        if snap["status"] != "READY":
            return None
        git_common_dir = state.get("git_common_dir")
        workspace = state.get("workspace")
        if not isinstance(git_common_dir, str) or not git_common_dir:
            return None
        if not isinstance(workspace, str) or not workspace:
            return None
        if Path(workspace).resolve() != expected_workspace.resolve():
            return None
        lock = RepoLock(Path(git_common_dir), expected_folder, Path(workspace))
        owner = lock.owner()
        if not all(owner.get(k) == v for k, v in lock.identity.items()):
            return None
        return rid
    except Exception:
        return None


def _write_text(stream, text: str):
    """写出普通文本，并在非 UTF-8 标准输出流下平滑降级编码。"""
    try:
        stream.write(text)
    except UnicodeEncodeError:
        encoding = getattr(stream, "encoding", None) or "ascii"
        stream.write(text.encode(encoding, errors="replace").decode(encoding))
    stream.flush()


def _runner_enabled(runners: dict, name: str) -> bool:
    """与 runners.route() 一致的执行器启用判定口径。"""
    backend = runners.get(name)
    return bool(backend and backend.get("cmd", True))


def _build_skill_data(root: Path, data_home: Path) -> tuple[dict, str]:
    """只读加载规划规程、合并生效角色与 profiles 及最小示例任务单。"""
    cfg = load_config(root, data_home)
    guide_path = checked_path(root, "prompts/plan_skill.md")
    if not guide_path.is_file():
        raise FileNotFoundError("缺少内置规划规程 prompts/plan_skill.md")
    guide = guide_path.read_text(encoding="utf-8")
    example_path = checked_path(root, "examples/demo.json")
    if not example_path.is_file():
        raise FileNotFoundError("缺少示例任务单 examples/demo.json")
    example_text = example_path.read_text(encoding="utf-8")
    example = json.loads(example_text)
    if not isinstance(example, dict):
        raise ValueError("示例任务单格式无效")
    runners = cfg["runners"]
    roles = {
        role: {
            "runner": cfg["roles"][role]["runner"],
            "model": cfg["roles"][role]["model"],
            "enabled": _runner_enabled(runners, cfg["roles"][role]["runner"]),
        }
        for role in ("implement", "review")
    }
    profiles = {}
    for name in sorted(cfg.get("profiles", {})):
        pair = cfg["profiles"][name]
        imp = pair["implement"]
        rev = pair["review"]
        imp_enabled = _runner_enabled(runners, imp["runner"])
        rev_enabled = _runner_enabled(runners, rev["runner"])
        profiles[name] = {
            "implement": {"runner": imp["runner"], "model": imp["model"], "enabled": imp_enabled},
            "review": {"runner": rev["runner"], "model": rev["model"], "enabled": rev_enabled},
            "enabled": imp_enabled and rev_enabled,
        }
    return {
        "guide": guide,
        "roles": roles,
        "profiles": profiles,
        "example": example,
    }, example_text


def _format_role_entry(entry: dict) -> str:
    model = entry["model"] if entry["model"] else "(默认)"
    enabled = "true" if entry["enabled"] else "false"
    return f"runner={entry['runner']}, model={model}, enabled={enabled}"


def _format_skill_text(data: dict, example_text: str) -> str:
    lines = [
        data["guide"].rstrip("\r\n"),
        "",
        "## 当前生效配置",
        "",
        "### 默认角色（roles）",
    ]
    for role in ("implement", "review"):
        lines.append(f"- {role}: {_format_role_entry(data['roles'][role])}")
    lines.extend(["", "### 可用角色组合（profiles）"])
    if data["profiles"]:
        for name, pair in data["profiles"].items():
            enabled = "true" if pair["enabled"] else "false"
            lines.append(f"- {name} (enabled={enabled}):")
            lines.append(f"  - implement: {_format_role_entry(pair['implement'])}")
            lines.append(f"  - review: {_format_role_entry(pair['review'])}")
    else:
        lines.append("- (无)")
    lines.extend([
        "",
        "## 最小示例任务单（examples/demo.json）",
        "",
        "```json",
        example_text.rstrip("\r\n"),
        "```",
    ])
    return "\n".join(lines) + "\n"


def _json_error(code, message):
    return 1, False, None, {"code": code, "message": message}


def _execute_json_action(action, args, *, root: Path, data_home: Path, factory):
    if action == "skill":
        try:
            data, _ = _build_skill_data(root, data_home)
        except (ValueError, OSError, RecursionError):
            return _json_error("operation_failed", "规划规程或配置加载失败")
        return 0, True, data, None
    if action == "validate":
        try:
            load_config(root, data_home)
        except (ValueError, OSError, RecursionError):
            return _json_error("operation_failed", "配置加载失败")
        try:
            project, plan = validate_tasks(args["file"].resolve(), root, data_home)
            validate_plan_utf8(plan)
        except (ValueError, OSError, RuntimeError, RecursionError):
            return _json_error("invalid_tasks", "任务单校验失败")
        return 0, True, {"project": project.name, "task_count": len(plan.tasks)}, None
    if action == "init":
        request_id = args.get("request_id")
        if request_id is not None:
            try:
                validate_request_id(request_id)
            except ValueError:
                return _json_error("invalid_arguments", "请求编号格式无效")
        try:
            load_config(root, data_home)
        except (ValueError, OSError, RecursionError):
            return _json_error("operation_failed", "配置加载失败")
        try:
            task_path = args["tasks"].resolve()
            payload = task_path.read_bytes()
        except (ValueError, OSError, RuntimeError):
            return _json_error("invalid_tasks", "任务单校验失败")
        # 使用单次读取的内存只读视图完成校验与初始化，不落临时文件，避免污染工作区或发生校验后漂移。
        frozen_tasks = _FrozenBytesView(payload)
        try:
            project, plan = validate_tasks(frozen_tasks, root, data_home)
            validate_plan_utf8(plan)
        except (ValueError, OSError, RuntimeError, RecursionError):
            return _json_error("invalid_tasks", "任务单校验失败")
        expected_sha256 = hashlib.sha256(payload).hexdigest()
        expected_task_ids = [t.id for t in plan.tasks]
        engine = Engine(root, factory or make_runner, on_progress=None, home=data_home)
        try:
            s = engine.init(
                frozen_tasks,
                args["allow_dirty"],
                request_id=request_id,
                expected_project=project,
            )
            data = {**run_snapshot(s, original_task_ids=expected_task_ids), "reused": bool(engine.reused)}
        except Busy:
            return _json_error("busy", "运行或工作区正被占用")
        except RequestConflict:
            return _json_error("request_conflict", "请求编号已绑定其他初始化参数")
        except RequestUnavailable:
            return _json_error("request_unavailable", "请求绑定对应的运行状态不可用，需人工核查")
        except Exception as exc:
            committed_rid = _verify_committed_init_run(
                engine,
                data_home=data_home,
                expected_project=plan.project,
                expected_workspace=project.workspace,
                expected_sha256=expected_sha256,
                expected_task_ids=expected_task_ids,
            )
            if committed_rid is not None:
                return 1, False, None, {
                    "code": "operation_failed",
                    "message": "运行已初始化但后续清理失败",
                    "run_id": committed_rid,
                }
            if isinstance(exc, (Blocked, ValueError, KeyError, TypeError, IndexError, StopIteration, AttributeError, RecursionError)):
                return _json_error("invalid_state", "工作区或运行状态不允许初始化")
            return _json_error("operation_failed", "初始化执行失败")
        return 0, True, data, None
    if action == "status":
        rid = args["rid"]
        if not rid:
            return _json_error("invalid_arguments", "status --json 需要指定单个运行编号")
        if not RUN_ID_RE.fullmatch(rid):
            return _json_error("invalid_arguments", "运行编号格式无效")
        try:
            folder = checked_path(data_home, f"runs/{rid}")
            state_path = checked_path(folder, "state.json")
            if not state_path.is_file():
                return _json_error("not_found", "未找到指定运行")
            s = read_state(data_home, rid)
            orig_ids = _read_original_task_ids(folder, s)
            data = run_snapshot(s, original_task_ids=orig_ids)
        except FileNotFoundError:
            return _json_error("not_found", "未找到指定运行")
        except (ValueError, KeyError, TypeError, IndexError, AttributeError, RecursionError):
            return _json_error("invalid_state", "运行状态无效")
        except OSError:
            return _json_error("operation_failed", "读取运行状态失败")
        return 0, True, data, None
    if action == "run":
        rid = args.pop("rid")
        if not RUN_ID_RE.fullmatch(rid):
            return _json_error("invalid_arguments", "运行编号格式无效")
        try:
            folder = checked_path(data_home, f"runs/{rid}")
            state_path = checked_path(folder, "state.json")
            if not state_path.is_file():
                return _json_error("not_found", "未找到指定运行")
            # 启动前先校验快照结构及原始任务顺序，避免在损坏状态上推进执行或漏执行任务。
            initial = read_state(data_home, rid)
            orig_ids = _read_original_task_ids(folder, initial)
            run_snapshot(initial, original_task_ids=orig_ids)
        except FileNotFoundError:
            return _json_error("not_found", "未找到指定运行")
        except (ValueError, KeyError, TypeError, IndexError, AttributeError, RecursionError):
            return _json_error("invalid_state", "运行状态无效")
        except OSError:
            return _json_error("operation_failed", "读取运行状态失败")
        engine = Engine(root, factory or make_runner, on_progress=None, home=data_home)
        try:
            s = engine.execute(rid, "run", **args)
            data = run_snapshot(s, original_task_ids=orig_ids)
        except Busy:
            return _json_error("busy", "运行或工作区正被占用")
        except FileNotFoundError:
            try:
                missing = not state_path.is_file()
            except OSError:
                missing = False
            if missing:
                return _json_error("not_found", "未找到指定运行")
            return _json_error("operation_failed", "命令执行失败")
        except ValueError as exc:
            code, message = _classify_run_value_error(exc, args)
            return _json_error(code, message)
        except (Blocked, KeyError, TypeError, IndexError, StopIteration, AttributeError, RecursionError):
            return _json_error("invalid_state", "运行状态无效")
        except (OSError, subprocess.SubprocessError):
            return _json_error("operation_failed", "命令执行失败")
        except Exception:
            return _json_error("operation_failed", "命令执行失败")
        exit_code = {"PAUSED": 2, "WAITING_MANUAL": 3}.get(s["status"], 0)
        return exit_code, True, data, None
    if action == "result":
        rid = args["rid"]
        if not RUN_ID_RE.fullmatch(rid):
            return _json_error("invalid_arguments", "运行编号格式无效")
        try:
            folder = checked_path(data_home, f"runs/{rid}")
            state_path = checked_path(folder, "state.json")
            if not state_path.is_file():
                return _json_error("not_found", "未找到指定运行")
            s = read_state(data_home, rid)
            orig_ids, declared_result = _read_original_task_meta(folder, s)
            snap = run_snapshot(s, original_task_ids=orig_ids)
            payload = validate_delivery(s, expected_result_file=declared_result)
        except FileNotFoundError:
            return _json_error("not_found", "未找到指定运行")
        except (ValueError, KeyError, TypeError, IndexError, AttributeError, RecursionError):
            return _json_error("invalid_state", "运行状态或交付结果无效")
        except OSError:
            return _json_error("operation_failed", "读取运行结果失败")
        if snap["status"] != "DONE":
            return _json_error("result_not_ready", "运行尚未完成，结果不可用")
        final_tree = s["final"]["tree"]
        if not isinstance(final_tree, str) or not _GIT_OID_RE.fullmatch(final_tree):
            return _json_error("invalid_state", "最终快照标识无效")
        return 0, True, {
            "run_id": snap["run_id"],
            "project": snap["project"],
            "status": snap["status"],
            "final_tree": final_tree,
            "tasks": snap["tasks"],
            "result": payload,
        }, None
    return _json_error("invalid_arguments", "该命令不支持 --json")


def _run_json(action, args, *, root: Path, home: Path | None, factory, out):
    # JSON 模式下隔离内部意外 stdout、预绑定流及底层 fd 1/2，隔离失败则中止执行并报错，待恢复后再写出单个 JSON 对象。
    try:
        with _isolate_json_stdio(out):
            try:
                resolved_root = Path(root)
                data_home = resolve_home(home)
                exit_code, ok, data, error = _execute_json_action(
                    action, args, root=resolved_root, data_home=data_home, factory=factory,
                )
            except Exception:
                exit_code, ok, data, error = _json_error("operation_failed", "命令执行失败")
    except OSError:
        return _emit_json_error(out, action, "operation_failed", "输出隔离失败")
    _emit_json(out, action, ok=ok, data=data, error=error)
    return exit_code


def parser(*, include_json=True):
    p = argparse.ArgumentParser(prog="wb")
    subs = p.add_subparsers(dest="action", required=True)
    skill = subs.add_parser("skill")
    if include_json:
        skill.add_argument("--json", action="store_true", dest="as_json")
    subs.add_parser("schema")
    validate = subs.add_parser("validate")
    validate.add_argument("file", type=Path)
    if include_json:
        validate.add_argument("--json", action="store_true", dest="as_json")
    preflight = subs.add_parser("preflight", help="独立只读预审任务单，不初始化运行")
    preflight.add_argument("file", type=Path)
    preflight.add_argument("--requirements", type=Path, help="原始需求说明文件（UTF-8）")
    preflight.add_argument("--profile", help="仅使用该组合的审查角色")
    init = subs.add_parser("init")
    init.add_argument("--tasks", type=Path, required=True)
    init.add_argument("--allow-dirty", action="store_true")
    init.add_argument("--request-id")
    if include_json:
        init.add_argument("--json", action="store_true", dest="as_json")
    run = subs.add_parser("run")
    run.add_argument("rid")
    run.add_argument("--from", dest="from_step", choices=["implement", "test", "review"])
    run.add_argument("--model")
    run.add_argument("--runner")
    run.add_argument("--profile", help="首次启动时为本次运行绑定实施和审查角色")
    run.add_argument("--reason")
    run.add_argument("--allow-scope-override", action="store_true")
    if include_json:
        run.add_argument("--json", action="store_true", dest="as_json")
    approve = subs.add_parser("approve")
    approve.add_argument("rid")
    approve.add_argument("--reason", required=True)
    rollback = subs.add_parser("rollback")
    rollback.add_argument("rid")
    rollback.add_argument("--to-start", action="store_true")
    abort = subs.add_parser("abort")
    abort.add_argument("rid")
    abort.add_argument("--reason", required=True)
    abort.add_argument("--rollback", action="store_true")
    status = subs.add_parser("status")
    status.add_argument("rid", nargs="?")
    if include_json:
        status.add_argument("--json", action="store_true", dest="as_json")
    result = subs.add_parser("result")
    result.add_argument("rid")
    if include_json:
        result.add_argument("--json", action="store_true", dest="as_json")
    subs.add_parser("stats").add_argument("--project")
    return p


def main(argv=None, *, root: Path = ENGINE_ROOT, home: Path | None = None, factory=None):
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    explicit_json = _has_json_flag(raw_argv)
    wants_help = _wants_help(raw_argv)
    default_json = _guess_command(raw_argv) == "result" and not wants_help
    json_mode = explicit_json or default_json
    # 仅在显式 --json 或请求帮助时注册 --json，防止 --j 等缩写意外被解析为 --json。
    cli_parser = parser(include_json=explicit_json or wants_help)
    json_out = sys.stdout
    try:
        if json_mode:
            with contextlib.redirect_stderr(io.StringIO()):
                args = vars(cli_parser.parse_args(raw_argv))
        else:
            args = vars(cli_parser.parse_args(raw_argv))
    except SystemExit as exc:
        if not exc.code:
            return 0
        if json_mode:
            return _emit_json_error(json_out, _guess_command(raw_argv), "invalid_arguments", "命令行参数无效")
        return 1
    action = args.pop("action")
    as_json = bool(args.pop("as_json", False)) or action == "result"
    if as_json:
        return _run_json(action, args, root=root, home=home, factory=factory, out=json_out)
    root = Path(root)
    data_home = resolve_home(home)
    progress = Progress() if action == "run" else None
    engine = Engine(root, factory or make_runner, on_progress=progress, home=data_home)
    try:
        if action == "skill":
            data, example_text = _build_skill_data(root, data_home)
            _write_text(sys.stdout, _format_skill_text(data, example_text))
        elif action == "schema":
            sys.stdout.write((root / "schema/tasks.v1.schema.json").read_text(encoding="utf-8"))
        elif action == "validate":
            load_config(root, data_home)
            project, plan = validate_tasks(args["file"].resolve(), root, data_home)
            print(project.name, project.workspace, len(plan.tasks), "项任务校验通过")
        elif action == "preflight":
            code, text = run_preflight(root, data_home, factory or make_runner, **args)
            _write_text(sys.stdout, text)
            return code
        elif action == "init":
            s = engine.init(args["tasks"].resolve(), args["allow_dirty"], request_id=args["request_id"])
            if engine.reused:
                print(s["run_id"], s["workspace"], f"已复用 ({s['status']})")
                print("wb status", s["run_id"])
            else:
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
