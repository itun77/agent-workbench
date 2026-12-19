import json
import os
import time
from collections import Counter
from pathlib import Path
from tempfile import NamedTemporaryFile

from .config import resolve_home
from .lock import history_lock


def atomic_write(path: Path, text: str):
    with NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", newline="\n",
                            delete=False) as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    for attempt in range(4):
        try:
            os.replace(f.name, path)
            return
        except PermissionError:
            if attempt == 3:
                raise
            time.sleep(0.05 * (attempt + 1))


def save_state(folder, state):
    atomic_write(folder / "state.json", json.dumps(state, ensure_ascii=False, indent=2) + "\n")


def summary(s, status):
    lines = [f"# {s['title']} · {status}", "", f"{s['project']} / {s['run_id']}",
             s["workspace"], f"{s['started_at']} — {s['ended_at']}"]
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
    return {**{k: s[k] for k in keys}, "history_version": 1, "status": target, "tasks": tasks}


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
                    if failure != "none":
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
