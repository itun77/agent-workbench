import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from .config import matches
from .models import Blocked, Reason as R


def impl_changes(engine, before, after, test_paths):
    """启发式筛出实现层变更：排除测试目录、显式对照测试及生成文件。"""
    excluded = set(test_paths)
    generated = engine.cfg["generated_files"]
    return {
        p: flag for p, flag in engine.snap.changes(before, after).items()
        if p not in excluded and not p.startswith("tests/")
        and not any(matches(rule, p) for rule in generated)
    }


def find_last_rejected(task):
    if task.get("last_rejected_tree"):
        return task["last_rejected_tree"], task.get("last_rejected_seq")
    # 兼容旧运行状态：仅在最近一次回滚之后的当前任务周期内查找驳回快照。
    for event in reversed(task["history"]):
        if event["step"] == "ROLLBACK":
            break
        if event["step"] == "REVIEW" and event.get("verdict") == "REJECT" and event.get("tree"):
            return event["tree"], event.get("seq")
    return None, None


def baseline_label(base_kind, base_review_seq=None):
    if base_kind == "previous_reject":
        return (f"上次驳回快照 #{base_review_seq}"
                if base_review_seq is not None else "上次驳回快照")
    return "任务起点快照"


def select_control_baseline(engine, tree, paths):
    t = engine.task
    start_impl = impl_changes(engine, t["tree_pre"], tree, paths)
    if any(flag != "A" for flag in start_impl.values()):
        return t["tree_pre"], "task_start", None
    return rejected_baseline(engine, tree, paths)


def rejected_baseline(engine, tree, paths):
    # 通过 engine._find_last_rejected 保留测试对 Engine._find_last_rejected 的桩兼容。
    prev_tree, prev_seq = engine._find_last_rejected()
    if not prev_tree:
        return None, None, None
    if not engine.snap.tree_exists(prev_tree):
        raise ValueError(f"上一轮驳回快照已不存在：{prev_tree}")
    if impl_changes(engine, prev_tree, tree, paths):
        return prev_tree, "previous_reject", prev_seq
    return None, None, None


def run_control(engine, event, test, prefix, tree, paths, base_tree,
                base_kind="task_start", base_review_seq=None, *, run_test_fn):
    t = engine.task
    # 测试文件归属仍按任务起点校验，避免首轮新增测试、次轮仅改实现时误判。
    changed = engine.snap.changes(t["tree_pre"], tree)
    if any(changed.get(p) not in ("A", "M") for p in paths):
        raise ValueError("对照要求指定的测试文件均为本任务新增或修改")
    if not engine.snap.tree_exists(base_tree):
        raise ValueError(f"对照基准快照已不存在：{base_tree}")
    log = prefix + "_control.log"
    # 按实际对照基准与候选版本的差异对称同步整个 tests/（含新增、修改、删除、改名及恢复原状），
    # 保证对照副本的测试与夹具环境与候选版本完全一致，实现层仍保持 base_tree。
    sync_paths = list(paths)
    seen_sync = set(sync_paths)
    remove = []
    for p, flag in sorted(engine.snap.changes(base_tree, tree).items()):
        if not p.startswith("tests/"):
            continue
        if flag == "D":
            remove.append(p)
        elif p not in seen_sync:
            sync_paths.append(p)
            seen_sync.add(p)
    with TemporaryDirectory(prefix="wb-control-") as tmp:
        workspace, control_tree = engine.snap.regression_copy(
            base_tree, tree, sync_paths, Path(tmp), remove=remove,
        )
        engine._begin(event)
        engine._emit("step_start", step="CONTROL", round=t["round"], suite="regression")
        try:
            code, duration = run_test_fn(test["argv"], workspace, engine.cfg["test_timeout_sec"],
                                         engine.folder / log)
        except (OSError, subprocess.SubprocessError) as exc:
            event.update(result="FAILED", failure_class=R.INTERRUPTED)
            engine._pause(R.INTERRUPTED, f"对照进程状态未确认 {exc}")
            return False
        engine.s["in_flight"] = None
        event["duration_sec"] += duration
        test["control"] = dict(base=base_tree, base_kind=base_kind,
                               base_review_seq=base_review_seq, tree=control_tree,
                               files=paths, synced_files=sync_paths, removed_files=remove,
                               candidate=tree, code=code, duration_sec=duration, log=log)
    if engine._tree() != tree:
        engine._emit("step_end", step="CONTROL", round=t["round"], suite="regression",
                     status="MUTATED", duration_sec=duration)
        raise Blocked(R.TEST_MUTATED, "对照测试期间工作区变化，须重新测试")
    output = (engine.folder / log).read_text(encoding="utf-8", errors="replace")
    # 超时、加载失败和混杂的环境错误不能作为回归证据。
    failed = re.search(r"^FAILED \(failures=\d+(?:, skipped=\d+)?\)$", output, re.M)
    assertion = re.search(r"^AssertionError(?::.*)?$", output, re.M)
    if code != 1 or not (failed or (assertion and "Traceback (most recent call last)" in output
                                     and not re.search(r"^ERROR: |^FAILED \(", output, re.M))):
        outcome = "TIMEOUT" if code == "timeout" else ("NOT_REPRODUCED" if code == 0 else "INCONCLUSIVE")
        test["control"]["outcome"] = outcome
        engine._emit("step_end", step="CONTROL", round=t["round"], suite="regression",
                     status=outcome, duration_sec=duration)
        # 已有文件也可能在本任务才新增接口，起点加载新版测试时可能在断言前报错。
        if (base_kind == "task_start" and code == 1 and outcome == "INCONCLUSIVE"
                and not engine.specs[engine.key].get("regression_tests")):
            try:
                previous, kind, seq = rejected_baseline(engine, tree, paths)
            except ValueError as exc:
                raise ValueError(
                    f"旧代码未复现明确的断言失败，退出码 {code}，见 {log}；且{exc}"
                ) from exc
            if previous and previous != base_tree:
                t.update(retry_base_tree=previous, retry_base_kind=kind, retry_base_review_seq=seq)
                engine.save()
                engine._emit("note", text=f"任务起点对照无法判定（见 {log}），改用{baseline_label(kind, seq)}")
                return run_control(engine, event, test, prefix + "_reject", tree, paths,
                                   previous, kind, seq, run_test_fn=run_test_fn)
        raise ValueError(f"旧代码未复现明确的断言失败，退出码 {code}，见 {log}")
    test["control"]["outcome"] = "OK"
    event["result"] = "OK"
    engine._emit("step_end", step="CONTROL", round=t["round"], suite="regression",
                 status="OK", duration_sec=duration)
    return True
