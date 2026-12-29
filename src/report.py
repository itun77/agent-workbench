import json
import math
import os
import re
import time
from collections import Counter
from pathlib import Path
from tempfile import NamedTemporaryFile

from .config import resolve_home, validate_result_file
from .lock import history_lock
from .models import Reason, Status, Step, TaskStatus

_VALID_STATUSES = frozenset(Status)
_VALID_STEPS = frozenset(Step)
_VALID_TASK_STATUSES = frozenset(TaskStatus)
_VALID_REASONS = frozenset(Reason)
_GIT_OID_RE = re.compile(r"[a-f0-9]{40}|[a-f0-9]{64}")
_UNSET = object()
RESULT_MAX_BYTES = 1024 * 1024
RESULT_MAX_DEPTH = 64


def _is_utf8_str(value):
    if not isinstance(value, str):
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def validate_plan_utf8(plan):
    """确保任务单所有文本字段均可编码为 UTF-8，提前拦截孤立代理码位。"""
    def check(value):
        if not _is_utf8_str(value):
            raise ValueError("任务单包含无效 UTF-8 文本")

    check(plan.project)
    check(plan.title)
    if plan.design_doc is not None:
        check(plan.design_doc)
    if plan.result_file is not None:
        check(plan.result_file)
    for item in plan.global_constraints:
        check(item)
    for task in plan.tasks:
        check(task.id)
        check(task.title)
        check(task.goal)
        check(task.test_suite)
        for seq in (task.allowed_files, task.acceptance, task.test_args, task.regression_tests):
            for item in seq:
                check(item)


def atomic_write(path: Path, text: str):
    tmp = None
    try:
        with NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", newline="\n",
                                delete=False) as f:
            tmp = f.name
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(4):
            try:
                os.replace(tmp, path)
                tmp = None
                return
            except PermissionError:
                if attempt == 3:
                    raise
                time.sleep(0.05 * (attempt + 1))
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def save_state(folder, state):
    atomic_write(folder / "state.json", json.dumps(state, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def validate_json_object(obj, *, max_depth: int = RESULT_MAX_DEPTH, max_bytes: int = RESULT_MAX_BYTES) -> dict:
    """迭代校验交付 JSON 对象：限顶层对象、合法 UTF-8、有限数、嵌套深度与大小上限。"""
    if not isinstance(obj, dict):
        raise ValueError("结果必须是 JSON 对象")
    stack = [(obj, 1)]
    while stack:
        value, depth = stack.pop()
        if depth > max_depth:
            raise ValueError(f"结果 JSON 嵌套深度超过上限 {max_depth}")
        if isinstance(value, dict):
            for key, item in value.items():
                if not _is_utf8_str(key):
                    raise ValueError("结果 JSON 键不是有效 UTF-8 字符串")
                stack.append((item, depth + 1))
        elif isinstance(value, list):
            for item in value:
                stack.append((item, depth + 1))
        elif isinstance(value, str):
            if not _is_utf8_str(value):
                raise ValueError("结果 JSON 字符串包含非法 Unicode 编码")
        elif value is None or isinstance(value, (bool, int)):
            continue
        elif isinstance(value, float):
            if not math.isfinite(value):
                raise ValueError("结果 JSON 不允许非有限数")
        else:
            raise ValueError("结果 JSON 包含不支持的数据类型")
    try:
        compact = json.dumps(obj, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError, RecursionError) as exc:
        raise ValueError("结果 JSON 无法安全序列化") from exc
    if len(compact) > max_bytes:
        raise ValueError(f"结果 JSON 超过大小上限 {len(compact)}/{max_bytes} 字节")
    return obj


def parse_strict_json_object(raw: bytes, *, max_bytes: int = RESULT_MAX_BYTES,
                             max_depth: int = RESULT_MAX_DEPTH) -> dict:
    """严格解析 UTF-8 无 BOM 的单个 JSON 对象，拒绝重复键、非有限数、非法编码与过深嵌套。"""
    if not isinstance(raw, (bytes, bytearray)):
        raise ValueError("结果内容必须是字节串")
    if len(raw) > max_bytes:
        raise ValueError(f"结果文件超过大小上限 {len(raw)}/{max_bytes} 字节")
    if raw.startswith(b"\xef\xbb\xbf"):
        raise ValueError("结果文件不允许包含 UTF-8 BOM")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("结果文件不是有效的 UTF-8 编码") from exc

    def reject_constant(token):
        raise ValueError(f"结果 JSON 不允许非有限数 {token}")

    def reject_duplicate_keys(pairs):
        out = {}
        for key, value in pairs:
            if key in out:
                raise ValueError(f"结果 JSON 包含重复键 {key!r}")
            out[key] = value
        return out

    try:
        parsed = json.loads(
            text,
            parse_constant=reject_constant,
            object_pairs_hook=reject_duplicate_keys,
        )
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("结果文件不是有效的严格 JSON") from exc
    return validate_json_object(parsed, max_depth=max_depth, max_bytes=max_bytes)


def validate_delivery(s: dict, *, expected_result_file=_UNSET):
    """核验运行状态中的 result_file 声明与冻结交付负载，返回已验证对象或 None。"""
    if not isinstance(s, dict):
        raise ValueError("运行状态格式无效")
    declared = s.get("result_file")
    if declared is not None:
        validate_result_file(declared)
    if expected_result_file is not _UNSET and declared != expected_result_file:
        raise ValueError("运行状态与任务单结果文件声明不一致")
    delivery = s.get("delivery")
    is_done_or_closing = s.get("status") == Status.DONE or s.get("closing") == Status.DONE
    if not is_done_or_closing:
        if delivery is not None:
            raise ValueError("未完成运行不应存在冻结交付结果")
        return None
    final = s.get("final")
    final_tree = final.get("tree") if isinstance(final, dict) else None
    if not isinstance(final_tree, str) or not _GIT_OID_RE.fullmatch(final_tree):
        raise ValueError("最终验收快照无效")
    if declared is None:
        if delivery is not None:
            raise ValueError("未声明结果文件的运行不应存在交付负载")
        return None
    if (not isinstance(delivery, dict)
            or set(delivery) != {"result_file", "final_tree", "payload"}
            or delivery["result_file"] != declared
            or delivery["final_tree"] != final_tree):
        raise ValueError("已声明结果文件的冻结交付负载缺失或损坏")
    return validate_json_object(delivery["payload"])


def run_snapshot(s, *, original_task_ids=None):
    """生成受显式白名单约束的运行进度快照。"""
    if not isinstance(s, dict):
        raise ValueError("运行状态格式无效")
    status = s["status"]
    current_step = s["current_step"]
    pause_reason = s["pause_reason"]
    order = s["task_order"]
    tasks_map = s["tasks"]
    repair_specs = s["repair_specs"]
    if (not _is_utf8_str(s["run_id"]) or not _is_utf8_str(s["project"])
            or not isinstance(status, str) or status not in _VALID_STATUSES
            or not isinstance(current_step, str) or current_step not in _VALID_STEPS
            or not isinstance(pause_reason, str) or pause_reason not in _VALID_REASONS
            or not isinstance(order, list) or not order
            or not isinstance(tasks_map, dict)
            or not isinstance(repair_specs, dict)):
        raise ValueError("运行状态字段无效")
    if any(not _is_utf8_str(k) for k in tasks_map) or any(not _is_utf8_str(k) for k in repair_specs):
        raise ValueError("任务映射键无效")
    repair_ids = set(repair_specs)
    if not repair_ids <= set(tasks_map):
        raise ValueError("修复任务映射不一致")
    orig_ids = set(tasks_map) - repair_ids
    if not orig_ids:
        raise ValueError("缺少原始任务")
    if original_task_ids is not None:
        if (not isinstance(original_task_ids, (list, tuple)) or not original_task_ids
                or any(not _is_utf8_str(tid) for tid in original_task_ids)
                or len(set(original_task_ids)) != len(original_task_ids)
                or set(original_task_ids) != orig_ids):
            raise ValueError("原始任务单与运行状态不一致")
    seen = set()
    tasks = []
    done = 0
    for tid in order:
        if not _is_utf8_str(tid) or tid in seen:
            raise ValueError("任务编号无效或重复")
        seen.add(tid)
        task = tasks_map[tid]
        if (not isinstance(task, dict)
                or not _is_utf8_str(task["title"])
                or not isinstance(task["status"], str) or task["status"] not in _VALID_TASK_STATUSES
                or type(task["round"]) is not int or task["round"] < 1):
            raise ValueError("任务状态字段无效")
        if task["status"] == TaskStatus.DONE:
            done += 1
        tasks.append({
            "id": tid,
            "title": task["title"],
            "status": task["status"],
            "round": task["round"],
        })
    orig_count = len(orig_ids)
    if original_task_ids is not None:
        if order[:orig_count] != list(original_task_ids):
            raise ValueError("任务执行顺序与原始任务单不一致")
    elif set(order[:orig_count]) != orig_ids:
        raise ValueError("任务执行顺序缺少或错排原始任务")
    if any(tid not in repair_ids for tid in order[orig_count:]):
        raise ValueError("任务执行顺序包含未知修复任务")
    idx = s["current_task_index"]
    if type(idx) is not int:
        raise ValueError("当前任务索引无效")
    if current_step == Step.FINAL:
        if (done != len(order) or idx != len(order)
                or not isinstance(s.get("final"), dict)):
            raise ValueError("最终阶段与任务进度不一致")
    else:
        if not (0 <= idx < len(order)):
            raise ValueError("当前任务索引无效")
        if (any(tasks_map[tid]["status"] != TaskStatus.DONE for tid in order[:idx])
                or any(tasks_map[tid]["status"] == TaskStatus.DONE for tid in order[idx:])):
            raise ValueError("当前任务进度与索引不一致")
    closing = s.get("closing")
    if closing is not None:
        if status in (Status.DONE, Status.ABORTED):
            raise ValueError("终态不应残留收尾标记")
        if not isinstance(closing, str) or closing not in (Status.DONE, Status.ABORTED):
            raise ValueError("收尾目标无效")
        ended_at = s.get("ended_at")
        if (not _is_utf8_str(ended_at) or not ended_at.strip()
                or s.get("in_flight") is not None
                or s.get("manual_pending") is not None):
            raise ValueError("收尾状态字段不完整")
        if closing == Status.DONE:
            final = s.get("final")
            final_tree = final.get("tree") if isinstance(final, dict) else None
            if (done != len(order) or current_step != Step.FINAL
                    or not _is_utf8_str(final_tree) or not final_tree.strip()):
                raise ValueError("完成收尾状态与最终验收结果不一致")
    if status == Status.DONE:
        final = s.get("final")
        final_tree = final.get("tree") if isinstance(final, dict) else None
        ended_at = s.get("ended_at")
        if (done != len(order) or current_step != Step.FINAL or pause_reason != Reason.NONE
                or not _is_utf8_str(final_tree) or not final_tree.strip()
                or not _is_utf8_str(ended_at) or not ended_at.strip()
                or closing is not None
                or s.get("in_flight") is not None
                or s.get("manual_pending") is not None):
            raise ValueError("完成状态与最终验收结果不一致")
    elif status == Status.ABORTED:
        ended_at = s.get("ended_at")
        if (pause_reason != Reason.NONE
                or not _is_utf8_str(ended_at) or not ended_at.strip()
                or closing is not None
                or s.get("in_flight") is not None
                or s.get("manual_pending") is not None):
            raise ValueError("中止状态字段不一致")
    if status in (Status.DONE, Status.ABORTED) or current_step == Step.FINAL:
        current_task_id = None
    else:
        current_task_id = order[idx]
    return {
        "run_id": s["run_id"],
        "project": s["project"],
        "status": status,
        "current_step": current_step,
        "current_task_id": current_task_id,
        "done": done,
        "total": len(order),
        "pause_reason": pause_reason,
        "tasks": tasks,
    }


def summary(s, status):
    lines = [f"# {s['title']} · {status}", "", f"{s['project']} / {s['run_id']}",
             s["workspace"], f"{s['started_at']} — {s['ended_at']}"]
    if status == "ABORTED" and s.get("abort_reason"):
        lines.append(f"中止原因：{s['abort_reason']}")
    for name in [*s["task_order"], "FINAL"]:
        t = s["final"] if name == "FINAL" else s["tasks"][name]
        lines.extend(["", f"## {name} {t.get('title', '')}"])
        if name != "FINAL":
            lines.extend([f"{t['status']}，第 {t['round']} 轮", ", ".join(t["changed_files"]),
                          t.get("review_summary") or "无审查结论"])
        for e in t["history"]:
            model = e.get("actual_model") or (
                f"{e['requested_model']}（仅请求值）" if e.get("requested_model") else "实际模型未知")
            lines.append(f"- {e['seq']} {e['step']} {e.get('runner') or ''} {model} "
                         f"{e['duration_sec']:.2f}s {e['result']} {e['failure_class']} "
                         f"{e.get('verdict') or ''} {e.get('override_reason') or ''}")
            if e.get("delivery_mode"):
                lines.append(f"  - {e.get('review_mode', 'full')} / {e['delivery_mode']}，"
                             f"发送 {e.get('prompt_bytes', '?')} 字节，差异 {e.get('diff_bytes', '?')} 字节")
            for test in e.get("tests", []):
                if control := test.get("control"):
                    if control.get("base_kind") == "previous_reject":
                        seq = control.get("base_review_seq")
                        base_text = f"上次驳回 #{seq} {control['base']}" if seq is not None else f"上次驳回 {control['base']}"
                    else:
                        base_text = f"起点 {control['base']}"
                    lines.append(f"  - 回归对照 {control['log']} 退出码 {control['code']}，"
                                 f"{base_text}，对照 {control['tree']}")
                lines.append(f"  - {test['log']} 退出码 {test['code']}，快照 {test['after']}")
    incomplete = [k for k in s["task_order"] if s["tasks"][k]["status"] != "DONE"]
    lines.extend(["", f"未完成任务 {', '.join(incomplete) or '无'}", f"最终验收快照 {s['final']['tree'] or '未通过'}",
                  f"最近备份 {s.get('last_backup') or '无'}"])
    return "\n".join(lines) + "\n"


def record(s, target):
    keys = ("run_id", "project", "title", "started_at", "ended_at", "engine_commit",
            "engine_dirty", "task_order", "final")
    task_keys = ("status", "round", "skipped", "history")
    tasks = {k: {field: t[field] for field in task_keys} for k, t in s["tasks"].items()}
    row = {**{k: s[k] for k in keys}, "history_version": 1, "status": target, "tasks": tasks}
    if target == "ABORTED" and s.get("abort_reason"):
        row["abort_reason"] = s["abort_reason"]
    return row


def _contains(path, row):
    found = False
    if path.exists():
        with path.open(encoding="utf-8") as f:
            for line in f:
                if not line.endswith("\n"):
                    raise ValueError("历史尾行不完整")
                old = json.loads(line)
                if old["run_id"] == row["run_id"]:
                    if old != row or found:
                        raise ValueError("历史运行编号冲突")
                    found = True
    return found


def history_contains(home, row):
    with history_lock(resolve_home(home)) as path:
        return _contains(path, row)


def append_once(home, row):
    with history_lock(resolve_home(home)) as path:
        path.parent.mkdir(parents=True, exist_ok=True)
        if not _contains(path, row):
            with path.open("a", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
                f.flush()
                os.fsync(f.fileno())


def _ratio(count, total):
    return count / total if total else None


def _model(event):
    actual = event.get("actual_model")
    requested = event.get("requested_model")
    return (event.get("runner") or "人工", actual or requested or "未知",
            "actual" if actual else "requested" if requested else "unknown",
            event.get("prompt_sha") or "")


def _summarize(rows):
    implementations, reviews = {}, {}
    rounds = Counter()
    overrides = Counter()
    for row in rows:
        for key, task in row["tasks"].items():
            group = "repair" if key.startswith("R") else "original"
            reviewed = {}
            worker = first = settled = None
            passed_first = False
            for e in task["history"]:
                step = e["step"]
                failure = e.get("failure_class", "none")
                if e.get("override_reason"):
                    overrides[step] += 1
                if step == "ROLLBACK":
                    worker = first = settled = None
                    passed_first = False
                    reviewed.clear()
                if step == "IMPLEMENT":
                    item = implementations.setdefault(_model(e), Counter())
                    item["attempts"] += 1
                    if failure not in (Reason.NONE, Reason.NEED_DECISION):
                        item["error_" + failure] += 1
                    worker = item if e.get("result") == "OK" else None
                    settled = None
                elif step == "TEST" and worker is not None and failure in ("none", "test_failed"):
                    settled = worker
                    if e["round"] == 1 and first is None:
                        first = worker
                    if failure == "test_failed":
                        settled["test_failed"] += 1
                        settled["rounds"] += 1
                        settled = None
                elif step == "REVIEW":
                    review = reviews.setdefault(_model(e), Counter())
                    review["attempts"] += 1
                    decision = e.get("verdict")
                    if decision in ("PASS", "REJECT", "BLOCKED"):
                        review[decision] += 1
                        if decision == "REJECT":
                            reviewed[e["seq"]] = review
                        if decision != "BLOCKED" and settled is not None:
                            settled["rounds"] += 1
                            if decision == "REJECT":
                                settled["review_rejected"] += 1
                            elif e["round"] == 1:
                                passed_first = True
                            settled = None
                    elif failure != "none":
                        review[failure] += 1
                elif step == "APPROVE" and e.get("related_review_seq") in reviewed:
                    reviewed[e["related_review_seq"]]["overturned"] += 1
            if task["status"] == "DONE" and not task["skipped"] and key in row.get("task_order", row["tasks"]):
                rounds[group] += task["round"]
                rounds[group + "_tasks"] += 1
                if first is not None:
                    first["first_tasks"] += 1
                    first["first_pass"] += int(passed_first)

    def groups(data):
        for (runner, model, kind, prompt_sha), c in sorted(data.items()):
            yield dict(runner=runner, model=model, model_kind=kind, prompt_sha=prompt_sha,
                       attempts=c["attempts"]), c

    result = dict(implementation=[], reviews=[], overrides=dict(overrides))
    for info, c in groups(implementations):
        failed = c["test_failed"] + c["review_rejected"]
        reasons = {k.removeprefix("error_"): v for k, v in c.items() if k.startswith("error_")}
        info.update(tasks=c["first_tasks"], first_pass_rate=_ratio(c["first_pass"], c["first_tasks"]),
                    rounds=c["rounds"], failed_rounds=failed, failure_rate=_ratio(failed, c["rounds"]),
                    test_failed=c["test_failed"], review_rejected=c["review_rejected"],
                    execution_errors=reasons)
        result["implementation"].append(info)
    for info, c in groups(reviews):
        decisions = c["PASS"] + c["REJECT"] + c["BLOCKED"]
        info.update(decisions=decisions, rejected=c["REJECT"], blocked=c["BLOCKED"],
                    reject_rate=_ratio(c["REJECT"], decisions), overturned=c["overturned"],
                    parse_failed=c["verdict_parse_failed"], failed=c["runner_failed"] + c["quota"])
        result["reviews"].append(info)
    result.update(tasks=rounds["original_tasks"], repair_tasks=rounds["repair_tasks"],
                  average_rounds=_ratio(rounds["original"], rounds["original_tasks"]),
                  average_repair_rounds=_ratio(rounds["repair"], rounds["repair_tasks"]))
    return result


def statistics(home: Path | None = None, project=None):
    path = resolve_home(home) / "data/history.jsonl"
    groups = {}
    if path.exists():
        with path.open(encoding="utf-8") as f:
            for line in f:
                row = json.loads(line)
                if not project or row["project"] == project:
                    groups.setdefault((row["project"], row["status"]), []).append(row)
    return [{"project": k[0], "status": k[1], "runs": len(rows), **_summarize(rows)}
            for k, rows in sorted(groups.items())]
