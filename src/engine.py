import hashlib
import json
import os
import re
import subprocess
import time
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from . import context, report
from .config import (ENGINE_ROOT, checked_path, load_config, load_project, matches, parse_tasks,
                     read_design, resolve_home, validate_tasks)
from .git_ops import Repository, Snapshots, child_env, tree_fingerprint
from .lock import RepoLock, allocate_run, file_lock
from .models import Baseline, Blocked, Reason as R
from .runners import prompt_limit, route, stop_tree, verdict


TERMINAL = {"DONE", "ABORTED"}
# 首项 resume 表示普通续跑，其他动作同时用于参数校验和状态提示。
TRANSITIONS = {
    R.RUNNER_FAILED: ("resume", "switch"), R.QUOTA: ("resume", "switch"),
    R.NO_CHANGES: ("implement", "test", "approve"),
    R.SCOPE: ("resume", "override"), R.LARGE: ("resume",),
    R.HEAD: ("resume",), R.INDEX: ("resume",),
    R.MAX_REVISIONS: ("implement", "approve"),
    R.REVIEW_BLOCKED: ("review", "implement", "test", "approve"),
    R.PARSE_FAILED: ("review", "implement", "test", "approve"),
    R.REVIEW_MUTATED: ("review",), R.TEST_MUTATED: ("test",),
    R.DIFF_LARGE: ("resume",), R.ROLLBACK: ("retry_rollback",),
    R.ROLLED_BACK: ("resume",), R.FINAL_FAILED: ("resume", "implement"),
    R.INTERRUPTED: ("confirm",),
}


def now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def new_task(title):
    return dict(title=title, status="PENDING", round=1, extra_rounds=0, seq=0,
                tree_pre=None, last_checked_tree=None, tested_tree=None, done_tree=None,
                scope_extra=[], review_summary=None, changed_files=[], history=[],
                skipped=False, evidence=[])


def read_state(home, rid):
    if not re.fullmatch(r"[0-9]{8}-[0-9]{3,}", rid):
        raise ValueError("运行编号不合法")
    folder = checked_path(resolve_home(home), f"runs/{rid}")
    state = json.loads(checked_path(folder, "state.json").read_bytes())
    if state["state_version"] != 1 or state["run_id"] != rid:
        raise ValueError("运行身份或状态版本不符")
    return state


def engine_version(root):
    if not (root / ".git").exists():
        return None, False
    git = ["git", "--no-optional-locks", "--literal-pathspecs", "-C", str(root)]
    head = subprocess.check_output([*git, "rev-parse", "HEAD"], env=child_env())
    files = subprocess.check_output([*git, "status", "--porcelain=v1", "-z",
                                     "--no-renames", "-uall"], env=child_env())
    return head.decode().strip(), any(files.split(b"\0"))


def run_test(argv, workspace, timeout, log):
    """只执行项目白名单中的测试命令，测试本身也可能产生工作区变更。"""
    start = time.monotonic()
    with log.open("xb") as f:
        f.write((json.dumps(argv, ensure_ascii=False) + "\n").encode())
        f.flush()
        # 无法终止进程树时不能在 Popen.__exit__ 中无限等待，留给中断恢复门禁。
        proc = subprocess.Popen(argv, cwd=workspace, env=child_env(), stdin=subprocess.DEVNULL,
                                stdout=f, stderr=subprocess.STDOUT,
                                start_new_session=os.name != "nt")
        try:
            code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            stop_tree(proc, f)
            code = "timeout"
        duration = time.monotonic() - start
        f.write(f"\nexit={code} elapsed={duration:.3f}s\n".encode())
    return code, duration


class Engine:
    def __init__(self, root: Path = ENGINE_ROOT, factory=None, on_progress=None,
                 home: Path | None = None):
        self.root = Path(root).resolve()
        self.home = resolve_home(home)
        self.factory = factory
        self.on_progress = on_progress

    def _emit(self, kind, **data):
        if self.on_progress is not None:
            self.on_progress({"kind": kind, **data})

    def save(self):
        report.save_state(self.folder, self.s)

    def init(self, path, allow_dirty=False):
        load_config(self.root, self.home)
        project, plan = validate_tasks(path, self.root, self.home)
        payload = path.read_bytes()
        if parse_tasks(json.loads(payload), project) != plan:
            raise ValueError("校验期间任务单发生变化")
        repo = Repository(project.workspace)
        self.folder = allocate_run(self.home)
        with file_lock(self.folder / "run.lock"):
            lock = RepoLock(repo.common_dir, self.folder, repo.root)
            lock.acquire()
            try:
                if not allow_dirty:
                    repo.check_clean(plan.design_doc)
                baseline = repo.baseline()
                if path.read_bytes() != payload or load_project(plan.project, self.root, self.home) != project:
                    raise ValueError("获取占用锁期间输入已发生变化")
                (self.folder / "tasks.json").write_bytes(payload)
                if plan.design_doc:
                    (self.folder / "proposal.md").write_bytes(read_design(repo.root, plan.design_doc))
                commit, dirty = engine_version(self.root)
                snaps = Snapshots(repo, self.folder, project.untracked_max_mb)
                start = snaps.snapshot("start")
                repo.check(baseline)
                self.s = dict(
                    state_version=1, run_id=self.folder.name, project=plan.project,
                    title=plan.title, global_constraints=list(plan.global_constraints),
                    design_doc=plan.design_doc, workspace=str(repo.root), git_common_dir=str(repo.common_dir),
                    engine_commit=commit, engine_dirty=dirty, allow_dirty=allow_dirty,
                    project_config={**asdict(project), "workspace": str(repo.root)},
                    tasks_sha256=hashlib.sha256(payload).hexdigest(), started_at=now(), ended_at=None,
                    status="READY", pause_reason="none", pause_detail="", base_head=baseline.head,
                    base_branch=baseline.branch, base_index_fingerprint=baseline.index_fingerprint,
                    tree_run_start=start, task_order=[t.id for t in plan.tasks],
                    current_task_index=0, current_step="IMPLEMENT", role_overrides={},
                    tasks={t.id: new_task(t.title) for t in plan.tasks}, repair_specs={},
                    in_flight=None, manual_pending=None, post=None, backup_seq=0,
                    final={"seq": 0, "tree": None, "history": []})
                self.save()
            except Exception:
                if not (self.folder / "state.json").exists():
                    lock.release()
                raise
            self._retire_refs(repo)
            return self.s

    def _retire_refs(self, repo):
        # 只清理本实例可证明已经结束、且绑定同一共享目录的运行。
        raw = repo.git("for-each-ref", "--format=%(refname) %(objectname)", "refs/wb/")
        for line in raw.splitlines():
            ref, sha = line.split()
            rid = os.fsdecode(ref.split(b"/")[2])
            if rid == self.folder.name or not re.fullmatch(r"[0-9]{8}-[0-9]{3,}", rid):
                continue
            if (self.home / "runs" / rid / "state.json").is_file():
                old = read_state(self.home, rid)
                if old["status"] in TERMINAL and old["git_common_dir"] == str(repo.common_dir):
                    repo.git("update-ref", "-d", os.fsdecode(ref), sha.decode())

    @property
    def key(self):
        return self.s["task_order"][self.s["current_task_index"]]

    @property
    def task(self):
        return self.s["tasks"][self.key]

    @property
    def base_final(self):
        return self.s["tasks"][self.s["task_order"][-1]]["done_tree"]

    @property
    def step(self):
        return self.s["current_step"]

    def _attach(self):
        s = self.s
        project = load_project(s["project"], self.root, self.home)
        if str(project.workspace) != s["workspace"]:
            raise ValueError("注册的工作区已变化")
        self.repo = Repository(project.workspace)
        if str(self.repo.common_dir) != s["git_common_dir"]:
            raise ValueError("Git 共享目录已变化")
        self.base = Baseline(s["base_head"], s["base_branch"], s["base_index_fingerprint"])
        self.cfg = s["project_config"]
        payload = (self.folder / "tasks.json").read_bytes()
        if hashlib.sha256(payload).hexdigest() != s["tasks_sha256"]:
            raise ValueError("已确认的任务单被修改")
        self.original_tasks = json.loads(payload)["tasks"]
        self.specs = {t["id"]: t for t in self.original_tasks}
        self.specs.update(s["repair_specs"])
        self.snap = Snapshots(self.repo, self.folder, self.cfg["untracked_max_mb"])
        if s["pause_reason"] == R.DIFF_LARGE and self.cfg["diff_max_bytes"] != project.diff_max_bytes:
            self._event("LIMIT", R.OVERRIDE, override_reason=(
                f"diff 上限 {self.cfg['diff_max_bytes']} → {project.diff_max_bytes}"))
            self.cfg["diff_max_bytes"] = project.diff_max_bytes

    def execute(self, rid, action="run", *, from_step=None, reason=None, runner=None, model=None,
                allow_scope_override=False, to_start=False, rollback=False, profile=None):
        self.folder = checked_path(self.home, f"runs/{rid}")
        if not re.fullmatch(r"[0-9]{8}-[0-9]{3,}", rid):
            raise ValueError("运行编号不合法")
        with file_lock(self.folder / "run.lock"):
            s = self.s = read_state(self.home, rid)
            if profile is not None and (action != "run" or s["status"] != "READY" or
                                        s["current_task_index"] or s["tasks"][s["task_order"][0]]["seq"]
                                        or runner is not None or model is not None or from_step):
                raise ValueError("--profile 只能在首次启动时单独指定")
            self.lock = RepoLock(Path(s["git_common_dir"]), self.folder, Path(s["workspace"]))
            if s["status"] in TERMINAL:
                if action != "run" or any(x is not None for x in (from_step, reason, runner, model)):
                    raise ValueError("运行已经结束")
                if self.lock.path.exists() and self.lock.owner()["run_id"] == rid:
                    self.lock.release()
                return s
            self.lock.check_owner()
            if s.get("closing"):
                # 已追加历史时只补收尾。写入之前中断则先复查 I11。
                if s["closing"] == "DONE" and not report.history_contains(
                        self.home, report.record(s, "DONE")):
                    self._attach()
                    s.pop("closing")
                    s["ended_at"] = None
                    s["final"]["tree"] = None
                    self.save()
                else:
                    return self._finish(s["closing"])
            if s["in_flight"]:
                if s["in_flight"]["step"] == "ROLLBACK":
                    s["in_flight"] = None
                    return self._pause(R.ROLLBACK, "回滚中断，核实现场后重试原目标")
                if s["pause_reason"] != R.INTERRUPTED:
                    return self._pause(R.INTERRUPTED, f"请确认原进程已停止 {s['in_flight']}")
                if action != "run" or not (reason or "").strip():
                    if action == "run" and not reason:
                        return s
                    raise ValueError("必须先确认原外部进程已停止")
            if action == "abort" and not rollback:
                return self._finish("ABORTED")
            try:
                self._attach()
                if action == "rollback" or (action == "abort" and rollback):
                    return self._rollback(to_start or rollback, action == "abort")
                self.config = load_config(self.root, self.home)
                if profile is not None:
                    pair = self.config.get("profiles", {}).get(profile)
                    if not pair:
                        raise ValueError(f"未定义角色组合 {profile}")
                    s["role_overrides"] = {role: route(self.config, {}, role, **choice)
                                           for role, choice in pair.items()}
                    s["profile"] = profile
                if action == "approve":
                    return self._approve(reason)
                if action != "run":
                    raise ValueError("不支持的动作")
                if self.factory is None and s["status"] == "READY" and self.step == "IMPLEMENT":
                    raise ValueError("未传入 Runner 工厂，请通过 wb CLI 执行")
                if not self._resume(from_step, reason, runner, model, allow_scope_override):
                    return s
                announced = None
                while s["status"] == "RUNNING":
                    if self.step == "FINAL":
                        if announced != ("FINAL", None):
                            announced = ("FINAL", None)
                            self._emit("final_start")
                        self._tests(final=True)
                    else:
                        current = (self.key, self.s["current_task_index"])
                        if announced != current:
                            announced = current
                            self._emit("task_start", index=self.s["current_task_index"] + 1,
                                       total=len(self.s["task_order"]), task=self.key,
                                       title=self.task["title"])
                        if s["post"]:
                            self._post_runner()
                        elif self.step == "TEST":
                            self._tests(final=False)
                        else:
                            self._dispatch()
                return s
            except Blocked as exc:
                self._event("GATE", exc.reason, result="PAUSED")
                return self._pause(exc.reason, exc.detail)

    def _record(self, bucket, step, failure=R.NONE, /, **details):
        e = dict(seq=bucket["seq"], step=step, round=bucket.get("round"), started_at=now(),
                 result="OK", failure_class=failure, duration_sec=0, runner=None, prompt_sha=None,
                 requested_model=None, actual_model=None, verdict=None, override_reason=None)
        e.update(details)
        bucket["history"].append(e)
        return e

    def _event(self, step, failure=R.NONE, **details):
        bucket = self.s["final"] if self.step == "FINAL" else self.task
        return self._record(bucket, step, failure, **details)

    def _pause(self, reason, detail):
        self.s.update(status="PAUSED", pause_reason=reason, pause_detail=detail)
        self.save()
        self._emit("paused", reason=str(reason))
        return self.s

    def _run(self, step):
        self.s.update(status="RUNNING", current_step=step, pause_reason="none", pause_detail="")
        self.save()

    def _task_start(self):
        i = self.s["current_task_index"]
        return (self.s["tasks"][self.s["task_order"][i - 1]]["done_tree"]
                if i else self.s["tree_run_start"])

    def _enter(self):
        if self.step != "FINAL" and self.task["status"] == "PENDING":
            start = self._task_start()
            self.task.update(status="IN_PROGRESS", tree_pre=start, last_checked_tree=start)

    def _tree(self):
        self.repo.check(self.base)
        return self.snap.snapshot()

    def _outside(self, tree):
        return self.snap.outside(self.task["tree_pre"], tree, self.specs[self.key]["allowed_files"],
                                 self.cfg["generated_files"], self.task["scope_extra"])

    def _scope(self, tree):
        paths = self._outside(tree)
        if paths:
            self.s["violations"] = paths
            raise Blocked(R.SCOPE, str(paths))

    def _reserve(self, step):
        name = "final" if step == "FINAL" else self.key
        target = self.s["final"] if step == "FINAL" else self.task
        folder = self.folder / name
        folder.mkdir(exist_ok=True)
        target["seq"] += 1
        self.save()
        return f"{name}/{target['seq']:02d}"

    def _begin(self, event):
        self.s["in_flight"] = dict(step=self.step, seq=event["seq"], round=event["round"])
        event["result"] = "RUNNING"
        self.save()

    def _backup(self, tree):
        seq = self.snap.backup(tree)
        self.s.update(backup_seq=seq, last_backup=self.snap.prefix + f"backup_{seq}")

    def _resume(self, start, reason, runner, model, override):
        s = self.s
        why = s["pause_reason"]
        waiting = s["status"] == "WAITING_MANUAL"
        allowed = TRANSITIONS.get(why, ("resume", "switch"))
        switching = runner is not None or model is not None
        if start and start not in allowed:
            raise ValueError("当前状态不允许从指定步骤启动")
        if override and (why != R.SCOPE or start or switching):
            raise ValueError("只能对当前越界清单单独授权")
        if override or why == R.INTERRUPTED:
            if not (reason or "").strip():
                raise ValueError("必须明确说明理由")
        elif reason is not None:
            raise ValueError("此处不接受理由参数")
        if switching and not start and ("switch" not in allowed or (waiting and runner is None)):
            raise ValueError("当前状态不能切换执行器")
        if not start and not override and why != R.INTERRUPTED and "resume" not in allowed:
            return False
        self._enter()
        desired = start.upper() if start else self.step
        if switching:
            if desired not in ("IMPLEMENT", "REVIEW"):
                raise ValueError("测试阶段不能切换模型")
            role = desired.lower()
            s["role_overrides"][role] = route(self.config, s["role_overrides"], role, runner, model)
        if why == R.INTERRUPTED:
            s["in_flight"] = None
            self._event("CONFIRM", R.OVERRIDE, override_reason=reason)
            if self.step == "IMPLEMENT":
                self.task["interruption"] = "外部执行中断"
            self.save()
        if waiting or s["manual_pending"]:
            pending = s["manual_pending"]
            output = checked_path(self.folder, pending["output"])
            if not switching and self.step == "REVIEW" and not output.is_file():
                return False
            s["post"] = dict(output=pending["output"], switch=switching, error=None)
            s["manual_pending"] = None
            # 等待期间可能追加同一序号的 GATE 事件。
            event = next(e for e in reversed(self.task["history"])
                         if e["seq"] == pending["seq"] and e["step"] == pending["step"])
            event["result"] = "REPLACED" if switching else "OK"
        if override:
            paths = self._outside(self._tree())
            if paths != s["violations"]:
                s["violations"] = paths
                raise Blocked(R.SCOPE, f"清单已变化，请重新核对 {paths}")
            self.task["scope_extra"].extend(paths)
            self._event("SCOPE", R.OVERRIDE, override_reason=reason, paths=paths)
        if self.step == "FINAL" and why == R.FINAL_FAILED:
            tree = self._tree()
            if start or tree != self.base_final:
                if not start and tree == s["final"]["paused_tree"]:
                    return False
                self._repair(tree, bool(start))
                return True
        elif start:
            if why == R.MAX_REVISIONS:
                self.task["round"] += 1
                self.task["extra_rounds"] += 1
            s["post"] = None
        if why == R.INTERRUPTED and self.step == "REVIEW":
            self._check_review(self._tree())
        self._run(desired)
        return True

    def _approve(self, reason):
        if "approve" not in TRANSITIONS.get(self.s["pause_reason"], ()) or not (reason or "").strip():
            raise ValueError("当前不可放行或理由为空")
        tree = self._tree()
        self._scope(tree)
        skipped = tree == self.task["tree_pre"]
        if not skipped and tree != self.task["tested_tree"]:
            raise ValueError("当前版本没有有效测试凭证")
        self.task["skipped"] = skipped
        self._event("APPROVE", R.OVERRIDE, override_reason=reason,
                    related_review_seq=self.task.get("review_seq"))
        self._done(tree, f"人工放行 {reason}")
        self.s["status"] = "READY"
        self.save()
        return self.s

    def _done(self, tree, summary):
        s, t = self.s, self.task
        self.snap.pin(self.key + "_done", tree)
        t.update(status="DONE", done_tree=tree, review_summary=summary,
                 changed_files=list(self.snap.changes(t["tree_pre"], tree)))
        s["current_task_index"] += 1
        step = "FINAL" if s["current_task_index"] == len(s["task_order"]) else "IMPLEMENT"
        s.update(current_step=step, pause_reason="none", pause_detail="")
        self._enter()
        self.save()

    def _retry(self, event, failure):
        t = self.task
        event["failure_class"] = failure
        if t["round"] >= 1 + self.cfg["max_revisions"] + t["extra_rounds"]:
            return self._pause(R.MAX_REVISIONS, str(failure))
        t["round"] += 1
        self._run("IMPLEMENT")

    def _commands(self, final=False):
        if final or self.key in self.s["repair_specs"]:
            names = self.cfg["final_suites"]
            extra = []
        else:
            spec = self.specs[self.key]
            names = [spec.get("test_suite", self.cfg["default_suite"])]
            extra = spec.get("test_args", [])
        return {name: self.cfg["test_suites"][name] + extra for name in names}

    def _fold_review(self, before, after, template, rules, name, limit, body, size=None):
        """审查超限时按单文件差异从大到小自动折叠结构化数据文件，并复验正文与提示词上限。"""
        diff_limit = self.cfg["diff_max_bytes"]
        candidates = self.snap.fold_candidates(before, after, self.cfg["generated_files"])
        if not candidates:
            if len(body) > diff_limit:
                raise Blocked(R.DIFF_LARGE, f"审查正文 {len(body)} 字节")
            raise Blocked(R.DIFF_LARGE,
                          f"审查提示词 {size} 字节超过 {name} 上限 {limit} 字节（差异 {len(body)} 字节）")
        folded = []
        count = 0
        folded_text = ""
        folded_meta = []
        total_diff = len(body)
        # 按当前超出量批量选取足够多的最大候选文件，避免逐文件重复执行 git diff。
        while count < len(candidates):
            need = max(0, total_diff - diff_limit)
            if limit is not None and size is not None:
                need = max(need, size - limit)
            shed = 0
            while count < len(candidates) and (shed == 0 or shed < need):
                item = candidates[count]
                folded.append(item)
                shed += item[2]
                count += 1
            body, stats, folded_stat, folded_meta = self.snap.patch_with_folded(
                before, after, self.cfg["generated_files"], folded)
            folded_text = context.format_folded(folded_stat, folded_meta)
            # 折叠摘要（含标题、换行与 generated_files 统计段）计入 diff 预算，与落盘补丁保持同一字节口径。
            total_diff = len(context.serialize_folded_patch(body, stats, folded_text))
            if total_diff > diff_limit:
                size = None
                continue
            prompt, digest = context.build(self.root, self.folder, "review", template, self.s,
                                           self.specs[self.key], self._commands(), body, stats,
                                           rules, folded=folded_text)
            size = len(prompt.encode("utf-8"))
            if limit is None or size <= limit:
                return body, stats, folded_text, folded_meta, prompt, digest
        if total_diff > diff_limit:
            raise Blocked(R.DIFF_LARGE, f"审查正文 {total_diff} 字节")
        raise Blocked(R.DIFF_LARGE,
                      f"审查提示词 {size} 字节超过 {name} 上限 {limit} 字节（差异 {len(body)} 字节）")

    def _dispatch(self):
        s, t = self.s, self.task
        tree = self._tree()
        self._scope(tree)
        review = self.step == "REVIEW"
        if review and tree != t["tested_tree"]:
            return self._run("TEST")
        body, stats = self.snap.patch(t["tree_pre"], tree, self.cfg["generated_files"])
        degraded = False
        folded_text = ""
        folded_meta = []
        if not review and len(body) > self.cfg["diff_max_bytes"]:
            body = self.repo.git("diff", "--stat", t["tree_pre"], tree)
            stats = b""
            degraded = True
        role = self.step.lower()
        cfg = self.config["roles"][role]
        selection = route(self.config, s["role_overrides"], role)
        name, model = selection["runner"], selection["model"]
        backend = self.config["runners"][name]
        rules = ""
        if (self.repo.root / "AGENTS.md").exists():
            rules = read_design(self.repo.root, "AGENTS.md").decode("utf-8")
        limit = prompt_limit(backend)
        if review and len(body) > self.cfg["diff_max_bytes"]:
            body, stats, folded_text, folded_meta, prompt, digest = self._fold_review(
                t["tree_pre"], tree, cfg["prompt"], rules, name, limit, body)
        else:
            prompt, digest = context.build(self.root, self.folder, role, cfg["prompt"], s,
                                           self.specs[self.key], self._commands(), body, stats, rules)
            size = len(prompt.encode("utf-8"))
            if limit is not None and size > limit:
                if review:
                    body, stats, folded_text, folded_meta, prompt, digest = self._fold_review(
                        t["tree_pre"], tree, cfg["prompt"], rules, name, limit, body, size)
                else:
                    if not degraded:
                        body = self.repo.git("diff", "--stat", t["tree_pre"], tree)
                        stats = b""
                        prompt, digest = context.build(self.root, self.folder, role, cfg["prompt"], s,
                                                       self.specs[self.key], self._commands(), body, stats, rules)
                        size = len(prompt.encode("utf-8"))
                    if size > limit:
                        raise Blocked(R.DIFF_LARGE,
                                      f"实施提示词 {size} 字节超过 {name} 上限 {limit} 字节（差异 {len(body)} 字节）")
        if self.factory is None:
            return self._pause(R.RUNNER_FAILED, "未传入 Runner 工厂")
        prefix = self._reserve(self.step) + ("_review" if review else "_impl")
        if review:
            (self.folder / (prefix + ".patch")).write_bytes(
                context.serialize_folded_patch(body, stats, folded_text))
        prompt_file = prefix + "_prompt.md"
        with (self.folder / prompt_file).open("x", encoding="utf-8", newline="\n") as f:
            f.write(prompt)
        output = prefix + (".md" if review else ".log")
        extra_event = {"folded_files": folded_meta} if folded_meta else {}
        event = self._event(self.step, runner=name, requested_model=model, prompt_sha=digest,
                            prompt=prompt_file, output=output, tree=tree, protocol=backend.get("protocol"),
                            **extra_event)
        runner = self.factory(name, backend)
        copy_dir = None
        workdir = self.repo.root
        copy_before = None
        if review and backend.get("protocol") == "agy":
            # Windows 超时后残留子进程可能占用副本文件，清理失败不应掩盖本次执行结果。
            copy_dir = TemporaryDirectory(prefix="wb-review-", ignore_cleanup_errors=True)
            try:
                workdir = self.snap.review_copy(tree, Path(copy_dir.name))
            except ValueError as exc:
                copy_dir.cleanup()
                raise Blocked(R.REVIEW_BLOCKED, f"审查副本导出失败：{exc}") from exc
            copy_before = tree_fingerprint(workdir)
        self._begin(event)
        self._emit("step_start", step=self.step, round=t["round"], runner=name, model=model)
        try:
            try:
                result = runner.run(prompt, workdir, self.folder / output, model,
                                    cfg["timeout_sec"], self.step)
            except (OSError, subprocess.SubprocessError) as exc:
                event.update(result="FAILED", failure_class=R.INTERRUPTED)
                return self._pause(R.INTERRUPTED, f"无法确认外部执行状态 {exc}")
            try:
                copy_mutated = copy_before is not None and tree_fingerprint(workdir) != copy_before
            except OSError:
                # 副本无法完整读取时无法证明未被修改，按被修改处理。
                copy_mutated = True
        finally:
            if copy_dir is not None:
                copy_dir.cleanup()
        event.update(result=result.status, duration_sec=result.duration_sec, exit_code=result.exit_code,
                     actual_model=result.actual_model)
        s["in_flight"] = None
        if copy_mutated:
            event.update(result="FAILED", failure_class=R.REVIEW_MUTATED)
            self._check_review(self._tree())
            t.pop("review_seq", None)
            s["post"] = None
            raise Blocked(R.REVIEW_MUTATED, "审查副本在审查期间被修改或无法校验，裁决作废")
        pending = dict(output=output, step=self.step, seq=event["seq"], task=self.key)
        if result.status == "WAITING_MANUAL":
            if result.packet:
                pending["packet"] = str(result.packet)
            s.update(status="WAITING_MANUAL", manual_pending=pending)
            self._emit("step_end", step=self.step, round=t["round"], runner=name, model=model,
                       status="WAITING_MANUAL", duration_sec=result.duration_sec)
        else:
            s["post"] = dict(**pending, error=result.error, switch=False)
        self.save()

    def _check_review(self, tree):
        t = self.task
        if tree != t["tested_tree"]:
            self._backup(tree)
            t["tested_tree"] = None
            self.task.pop("review_seq", None)
            self.s["post"] = None
            raise Blocked(R.REVIEW_MUTATED, "审查期间现场已变化，裁决作废")

    def _post_runner(self):
        s, t = self.s, self.task
        post = s["post"]
        event = next(e for e in reversed(t["history"]) if e["step"] == self.step)
        tree = self._tree()
        if self.step == "REVIEW":
            self._check_review(tree)
        if post["switch"]:
            self._scope(tree)
            s["post"] = None
            self.save()
            return
        path = checked_path(self.folder, post["output"])
        if event["result"] != "OK" or event.get("exit_code") not in (None, 0):
            text = (post["error"] or "") + (context.tail(path) if path.exists() else "")
            patterns = self.config["runners"][event["runner"]].get("quota_patterns", [])
            why = R.QUOTA if any(x.lower() in text.lower() for x in patterns) else R.RUNNER_FAILED
            event["failure_class"] = why
            t["interruption"] = text[-500:]
            s["post"] = None
            self._emit("step_end", step=self.step, round=t["round"], runner=event["runner"],
                       model=event["requested_model"], status=f"FAIL ({why})",
                       duration_sec=event["duration_sec"])
            return self._pause(why, text[-500:])
        if self.step == "IMPLEMENT":
            if tree == t["last_checked_tree"]:
                s["post"] = None
                event["failure_class"] = R.NO_CHANGES
                self._emit("step_end", step=self.step, round=t["round"], runner=event["runner"],
                           model=event["requested_model"], status="NO_CHANGES",
                           duration_sec=event["duration_sec"])
                return self._pause(R.NO_CHANGES, context.tail(path) if path.exists() else "未检测到人工修改")
            self._scope(tree)
            t.pop("interruption", None)
            s["post"] = None
            self._emit("step_end", step=self.step, round=t["round"], runner=event["runner"],
                       model=event["requested_model"], status="OK",
                       duration_sec=event["duration_sec"])
            return self._run("TEST")
        decision, summary = verdict(path.read_text(encoding="utf-8", errors="replace") if path.is_file() else "")
        event.update(verdict=decision, summary=summary)
        t["review_seq"] = event["seq"]
        if path.exists():
            t["last_review"] = post["output"]
        s["post"] = None
        if decision == "PASS":
            current = self._tree()
            self._check_review(current)
            self._scope(current)
            self._emit("step_end", step=self.step, round=t["round"], runner=event["runner"],
                       model=event["requested_model"], status="PASS",
                       duration_sec=event["duration_sec"])
            return self._done(current, summary)
        if decision == "REJECT":
            self.snap.pin(self.key + "_rejected", tree)
            t.update(last_rejected_tree=tree, last_rejected_seq=event["seq"])
            self._emit("step_end", step=self.step, round=t["round"], runner=event["runner"],
                       model=event["requested_model"], status="REJECT",
                       duration_sec=event["duration_sec"], summary=summary)
            return self._retry(event, R.REVIEW_REJECTED)
        why = R.REVIEW_BLOCKED if decision == "BLOCKED" else R.PARSE_FAILED
        event["failure_class"] = why
        self._emit("step_end", step=self.step, round=t["round"], runner=event["runner"],
                   model=event["requested_model"], status=decision or "PARSE_FAILED",
                   duration_sec=event["duration_sec"],
                   summary=summary if decision == "BLOCKED" else None)
        if (decision == "BLOCKED" and self.config["runners"][event["runner"]]["type"] == "subprocess"
                and t.get("retry_evidence_tree") != tree
                and path.read_text(encoding="utf-8", errors="replace").rstrip().splitlines()[-3:-2]
                == ["EVIDENCE: REGRESSION"]):
            spec_paths = self.specs[self.key].get("regression_tests")
            paths = spec_paths or [
                p for p, flag in self.snap.changes(t["tree_pre"], tree).items()
                if flag in ("A", "M") and p.startswith("tests/") and Path(p).name.startswith("test_")
                and p.endswith(".py")]
            if paths:
                if spec_paths:
                    base_tree, base_kind, base_review_seq = t["tree_pre"], "task_start", None
                else:
                    try:
                        base_tree, base_kind, base_review_seq = self._select_control_baseline(tree, paths)
                    except ValueError as exc:
                        self._emit("note", text=f"跳过自动补测：{exc}，已保留当前测试凭证")
                        return self._pause(why, f"{summary or '缺少回归对照'}（{exc}）")
                if not base_tree:
                    self._emit("note", text="跳过自动补测：无可对照的旧实现基准，已保留当前测试凭证")
                    return self._pause(why, f"{summary or '缺少回归对照'}（无可对照旧实现基准，未自动补测）")
                event["evidence_retry"] = paths
                t.update(retry_evidence_tree=tree, retry_tests=paths,
                         retry_base_tree=base_tree, retry_base_kind=base_kind,
                         retry_base_review_seq=base_review_seq)
                base_note = self._baseline_label(base_kind, base_review_seq)
                self._emit("note", text=f"自动补测：审查请求回归对照证据（基准：{base_note}）")
                return self._run("TEST")
        self._pause(why, summary or "没有有效的终止裁决")

    def _impl_changes(self, before, after, test_paths):
        """启发式筛出实现层变更：排除测试目录、显式对照测试及生成文件。"""
        excluded = set(test_paths)
        generated = self.cfg["generated_files"]
        return {
            p: flag for p, flag in self.snap.changes(before, after).items()
            if p not in excluded and not p.startswith("tests/")
            and not any(matches(rule, p) for rule in generated)
        }

    def _find_last_rejected(self):
        t = self.task
        if t.get("last_rejected_tree"):
            return t["last_rejected_tree"], t.get("last_rejected_seq")
        # 兼容旧运行状态：仅在最近一次回滚之后的当前任务周期内查找驳回快照。
        for event in reversed(t["history"]):
            if event["step"] == "ROLLBACK":
                break
            if event["step"] == "REVIEW" and event.get("verdict") == "REJECT" and event.get("tree"):
                return event["tree"], event.get("seq")
        return None, None

    @staticmethod
    def _baseline_label(base_kind, base_review_seq=None):
        if base_kind == "previous_reject":
            return (f"上次驳回快照 #{base_review_seq}"
                    if base_review_seq is not None else "上次驳回快照")
        return "任务起点快照"

    def _select_control_baseline(self, tree, paths):
        t = self.task
        start_impl = self._impl_changes(t["tree_pre"], tree, paths)
        if any(flag != "A" for flag in start_impl.values()):
            return t["tree_pre"], "task_start", None
        return self._rejected_baseline(tree, paths)

    def _rejected_baseline(self, tree, paths):
        prev_tree, prev_seq = self._find_last_rejected()
        if not prev_tree:
            return None, None, None
        if not self.snap.tree_exists(prev_tree):
            raise ValueError(f"上一轮驳回快照已不存在：{prev_tree}")
        if self._impl_changes(prev_tree, tree, paths):
            return prev_tree, "previous_reject", prev_seq
        return None, None, None

    def _control(self, event, test, prefix, tree, paths, base_tree,
                 base_kind="task_start", base_review_seq=None):
        t = self.task
        # 测试文件归属仍按任务起点校验，避免首轮新增测试、次轮仅改实现时误判。
        changed = self.snap.changes(t["tree_pre"], tree)
        if any(changed.get(p) not in ("A", "M") for p in paths):
            raise ValueError("对照要求指定的测试文件均为本任务新增或修改")
        if not self.snap.tree_exists(base_tree):
            raise ValueError(f"对照基准快照已不存在：{base_tree}")
        log = prefix + "_control.log"
        # 按实际对照基准与候选版本的差异对称同步整个 tests/（含新增、修改、删除、改名及恢复原状），
        # 保证对照副本的测试与夹具环境与候选版本完全一致，实现层仍保持 base_tree。
        sync_paths = list(paths)
        seen_sync = set(sync_paths)
        remove = []
        for p, flag in sorted(self.snap.changes(base_tree, tree).items()):
            if not p.startswith("tests/"):
                continue
            if flag == "D":
                remove.append(p)
            elif p not in seen_sync:
                sync_paths.append(p)
                seen_sync.add(p)
        with TemporaryDirectory(prefix="wb-control-") as tmp:
            workspace, control_tree = self.snap.regression_copy(
                base_tree, tree, sync_paths, Path(tmp), remove=remove,
            )
            self._begin(event)
            self._emit("step_start", step="CONTROL", round=t["round"], suite="regression")
            try:
                code, duration = run_test(test["argv"], workspace, self.cfg["test_timeout_sec"],
                                          self.folder / log)
            except (OSError, subprocess.SubprocessError) as exc:
                event.update(result="FAILED", failure_class=R.INTERRUPTED)
                self._pause(R.INTERRUPTED, f"对照进程状态未确认 {exc}")
                return False
            self.s["in_flight"] = None
            event["duration_sec"] += duration
            test["control"] = dict(base=base_tree, base_kind=base_kind,
                                   base_review_seq=base_review_seq, tree=control_tree,
                                   files=paths, synced_files=sync_paths, removed_files=remove,
                                   candidate=tree, code=code, duration_sec=duration, log=log)
        if self._tree() != tree:
            self._emit("step_end", step="CONTROL", round=t["round"], suite="regression",
                       status="MUTATED", duration_sec=duration)
            raise Blocked(R.TEST_MUTATED, "对照测试期间工作区变化，须重新测试")
        output = (self.folder / log).read_text(encoding="utf-8", errors="replace")
        # 超时、加载失败和混杂的环境错误不能作为回归证据。
        failed = re.search(r"^FAILED \(failures=\d+(?:, skipped=\d+)?\)$", output, re.M)
        assertion = re.search(r"^AssertionError(?::.*)?$", output, re.M)
        if code != 1 or not (failed or (assertion and "Traceback (most recent call last)" in output
                                         and not re.search(r"^ERROR: |^FAILED \(", output, re.M))):
            outcome = "TIMEOUT" if code == "timeout" else ("NOT_REPRODUCED" if code == 0 else "INCONCLUSIVE")
            test["control"]["outcome"] = outcome
            self._emit("step_end", step="CONTROL", round=t["round"], suite="regression",
                       status=outcome, duration_sec=duration)
            # 已有文件也可能在本任务才新增接口，起点加载新版测试时可能在断言前报错。
            if (base_kind == "task_start" and code == 1 and outcome == "INCONCLUSIVE"
                    and not self.specs[self.key].get("regression_tests")):
                try:
                    previous, kind, seq = self._rejected_baseline(tree, paths)
                except ValueError as exc:
                    raise ValueError(
                        f"旧代码未复现明确的断言失败，退出码 {code}，见 {log}；且{exc}"
                    ) from exc
                if previous and previous != base_tree:
                    t.update(retry_base_tree=previous, retry_base_kind=kind, retry_base_review_seq=seq)
                    self.save()
                    self._emit("note", text=f"任务起点对照无法判定（见 {log}），改用{self._baseline_label(kind, seq)}")
                    return self._control(event, test, prefix + "_reject", tree, paths, previous, kind, seq)
            raise ValueError(f"旧代码未复现明确的断言失败，退出码 {code}，见 {log}")
        test["control"]["outcome"] = "OK"
        event["result"] = "OK"
        self._emit("step_end", step="CONTROL", round=t["round"], suite="regression",
                   status="OK", duration_sec=duration)
        return True

    def _tests(self, final):
        target = self.s["final"] if final else self.task
        if final:
            target["tree"] = None
        else:
            target.update(tested_tree=None, evidence=[])
        self.save()
        before = self._tree()
        if final and before != self.base_final:
            return self._final_failed(before, "回归开始前现场已偏移")
        if not final:
            self._scope(before)
        prefix = self._reserve(self.step)
        event = self._event(self.step, tests=[], tree=before)
        for suite, argv in self._commands(final).items():
            if event["tests"]:
                current = self._tree()
                if current != before:
                    if final:
                        return self._final_failed(current, "两个套件之间现场变化")
                    self._scope(current)
                    return self._unstable(event, current)
            log = f"{prefix}_test_{suite}.log"
            self._begin(event)
            self._emit("step_start", step=self.step, round=None if final else target["round"], suite=suite)
            try:
                code, duration = run_test(argv, self.repo.root, self.cfg["test_timeout_sec"],
                                          self.folder / log)
            except (OSError, subprocess.SubprocessError) as exc:
                event.update(result="FAILED", failure_class=R.INTERRUPTED)
                return self._pause(R.INTERRUPTED, f"测试进程状态未确认 {exc}")
            self.s["in_flight"] = None
            event["duration_sec"] += duration
            test = dict(argv=argv, log=log, code=code, before=before, after=None, duration_sec=duration)
            event["tests"].append(test)
            event["result"] = "OK" if code == 0 else "FAILED"
            after = self._tree()
            test["after"] = after
            if final:
                if code != 0 or before != after:
                    status = f"FAIL exit={code}" if code != 0 else "MUTATED"
                    self._emit("step_end", step="FINAL", round=None, suite=suite,
                               status=status, duration_sec=duration)
                    event["failure_class"] = R.FINAL_FAILED
                    return self._final_failed(after, f"{suite} 退出 {code}，日志 {log}")
                self._emit("step_end", step="FINAL", round=None, suite=suite,
                           status="OK", duration_sec=duration)
            else:
                target["last_checked_tree"] = after
                self._scope(after)
                if before != after:
                    self._emit("step_end", step="TEST", round=target["round"], suite=suite,
                               status="MUTATED", duration_sec=duration)
                    return self._unstable(event, after)
                if code != 0:
                    self._emit("step_end", step="TEST", round=target["round"], suite=suite,
                               status=f"FAIL exit={code}", duration_sec=duration)
                    target.update(retesting=False, failed_log=log)
                    return self._retry(event, R.TEST_FAILED)
                self._emit("step_end", step="TEST", round=target["round"], suite=suite,
                           status="OK", duration_sec=duration)
            self.save()
        if final:
            current = self._tree()
            if current != self.base_final:
                return self._final_failed(current, "最终确认时工作区已变化")
            target["tree"] = current
            return self._finish("DONE")
        spec_paths = self.specs[self.key].get("regression_tests")
        paths = spec_paths
        base_tree, base_kind, base_review_seq = target["tree_pre"], "task_start", None
        if not spec_paths and target.get("retry_evidence_tree") == before:
            paths = target["retry_tests"]
            if target.get("retry_base_tree"):
                base_tree = target["retry_base_tree"]
                base_kind = target.get("retry_base_kind") or "task_start"
                base_review_seq = target.get("retry_base_review_seq")
            else:
                try:
                    base_tree, base_kind, base_review_seq = self._select_control_baseline(before, paths)
                except ValueError as exc:
                    event.update(result="PAUSED", failure_class=R.REVIEW_BLOCKED)
                    return self._pause(R.REVIEW_BLOCKED, f"回归对照未通过：{exc}")
                if not base_tree:
                    event.update(result="PAUSED", failure_class=R.REVIEW_BLOCKED)
                    return self._pause(R.REVIEW_BLOCKED, "回归对照未通过：无可对照的旧实现基准")
                target.update(retry_base_tree=base_tree, retry_base_kind=base_kind,
                              retry_base_review_seq=base_review_seq)
                self.save()
                base_note = self._baseline_label(base_kind, base_review_seq)
                self._emit("note", text=f"恢复补测基准：{base_note}")
        if paths:
            try:
                if not self._control(event, test, prefix, before, paths,
                                     base_tree, base_kind, base_review_seq):
                    return
            except (ValueError, OSError, subprocess.SubprocessError) as exc:
                event.update(result="PAUSED", failure_class=R.REVIEW_BLOCKED)
                return self._pause(R.REVIEW_BLOCKED, f"回归对照未通过：{exc}")
        target.update(tested_tree=before, retesting=False, evidence=event["tests"])
        self.snap.pin("tested", before)
        self._run("REVIEW")

    def _unstable(self, event, current):
        event["failure_class"] = R.TEST_MUTATED
        self.task["last_checked_tree"] = current
        if self.task.get("retesting"):
            self.task["retesting"] = False
            return self._pause(R.TEST_MUTATED, "连续测试均修改工作区")
        self.task["retesting"] = True
        return self._run("TEST")

    def _final_failed(self, tree, detail):
        final = self.s["final"]
        final.update(paused_tree=tree, failure=detail,
                     changed_files=list(self.snap.changes(self.base_final, tree)))
        self._pause(R.FINAL_FAILED, detail)

    def _repair(self, tree, implement):
        s = self.s
        final = s["final"]
        keys = s["task_order"]
        name = f"R{len(s['repair_specs']) + 1}"
        allowed = sorted({p for key in keys for p in self.specs[key]["allowed_files"]})
        extra = sorted({p for key in keys for p in s["tasks"][key]["scope_extra"]})
        # 回滚后可能在启动套件前就检测到偏移，不能把回滚记录当作测试。
        evidence = [test["log"] for e in final["history"][-1:]
                    if e["step"] == "FINAL" for test in e["tests"]]
        spec = dict(id=name, title=f"修复最终回归 {final['seq']}", goal=final["failure"],
                    allowed_files=allowed, acceptance=[a for task in self.original_tasks
                                                      for a in task["acceptance"]],
                    final_logs=evidence, source_seq=final["seq"], baseline=self.base_final)
        s["repair_specs"][name] = self.specs[name] = spec
        keys.append(name)
        s["tasks"][name] = new_task(spec["title"])
        s["current_step"] = "IMPLEMENT"
        self._enter()
        self.task["scope_extra"] = extra
        if not implement:
            self._event("IMPLEMENT", runner="human", tree=tree)
            s["post"] = dict(output=f"{name}/manual", switch=False, error=None)
        self._run("IMPLEMENT")

    def _rollback(self, to_start, abort):
        s = self.s
        target = s["tree_run_start"] if to_start else (
            self.base_final if self.step == "FINAL" else self.task["tree_pre"] or self._task_start())
        info = dict(target=target, to_start=to_start, abort=abort)
        if s.get("recovery") and s["recovery"] != info:
            raise ValueError("必须重试原回滚目标")
        self.repo.check(self.base)
        s.update(in_flight={"step": "ROLLBACK"}, recovery=info)
        self.save()
        try:
            self.snap.rollback(target, self.base)
        finally:
            s["in_flight"] = None
            seq = self.snap.last_backup_seq
            if seq is not None:
                s.update(backup_seq=seq, last_backup=self.snap.prefix + f"backup_{seq}")
        s.pop("recovery")
        s.update(manual_pending=None, post=None)
        recorded = None if self.step == "FINAL" else self.key
        self._event("ROLLBACK", R.ROLLED_BACK, target=target)
        if abort:
            return self._finish("ABORTED")
        reset = []
        if to_start:
            s["task_order"] = [t["id"] for t in self.original_tasks]
            reset = s["task_order"]
            s.update(current_task_index=0, current_step="IMPLEMENT")
        elif self.step != "FINAL":
            reset = [self.key]
            s["current_step"] = "IMPLEMENT"
        for key in reset:
            old = s["tasks"][key]
            # 整次回滚时，其他已执行任务也写入回滚边界，避免重启后误复用旧周期的驳回快照。
            if key != recorded and old["history"]:
                self._record(old, "ROLLBACK", R.ROLLED_BACK, target=target)
            s["tasks"][key] = dict(new_task(old["title"]), history=old["history"],
                                   seq=old["seq"], scope_extra=old["scope_extra"])
        return self._pause(R.ROLLED_BACK, target)

    def _finish(self, target):
        s = self.s
        if not s.get("closing"):
            s.update(closing=target, ended_at=now(), in_flight=None, manual_pending=None)
            self.save()
        report.atomic_write(self.folder / "summary.md", report.summary(s, target))
        report.append_once(self.home, report.record(s, target))
        s.update(status=target, pause_reason="none", pause_detail="")
        s.pop("closing")
        self.save()
        self.lock.release()
        return s
