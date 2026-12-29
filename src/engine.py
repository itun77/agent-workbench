import hashlib
import json
import os
import re
import stat
import subprocess
import time
from contextlib import ExitStack
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from . import context, regression, report, review_prep
from .config import (ENGINE_ROOT, checked_path, is_link, load_config, load_project,
                     read_design, resolve_home, validate_tasks)
from .git_ops import Repository, Snapshots, _git_executable, child_env, tree_fingerprint
from .lock import RepoLock, allocate_run, file_lock, request_lock
from .models import Baseline, Blocked, Reason as R
from .request_store import (RequestConflict, RequestUnavailable, _FrozenInput,
                            load_request_binding, publish_request_binding, validate_request_id)
from .runners import (InvalidVerdict, encode_prompt, parse_result, prompt_limit, route, stop_tree)


TERMINAL = {"DONE", "ABORTED"}
# 首项 resume 表示普通续跑，其他动作同时用于参数校验和状态提示。
TRANSITIONS = {
    R.RUNNER_FAILED: ("resume", "switch"), R.QUOTA: ("resume", "switch"),
    R.NO_CHANGES: ("implement", "test", "approve"),
    R.NEED_DECISION: ("implement",),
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


def size_level(size):
    if size >= 200_000:
        return "high"
    if size >= 150_000:
        return "warning"
    return "notice" if size >= 100_000 else "normal"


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
    git = [_git_executable(), "--no-optional-locks", "--literal-pathspecs", "-C", str(root)]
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
        self.reused = False

    def _emit(self, kind, **data):
        if self.on_progress is not None:
            self.on_progress({"kind": kind, **data})

    def save(self):
        report.save_state(self.folder, self.s)

    def _init_fresh(self, path, payload: bytes, tasks_sha256: str, project, plan,
                    allow_dirty: bool, request_id: str | None, binding_path: Path | None):
        repo = Repository(project.workspace)
        self.folder = allocate_run(self.home)
        with file_lock(self.folder / "run.lock"):
            lock = RepoLock(repo.common_dir, self.folder, repo.root)
            lock.acquire()
            binding_published = False
            start = None
            snaps = None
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
                if plan.result_file is not None and snaps.path_exists_in_tree(start, plan.result_file):
                    raise ValueError(f"起始快照已存在声明的结果文件 {plan.result_file}")
                repo.check(baseline)
                self.s = dict(
                    state_version=1, run_id=self.folder.name, project=plan.project,
                    title=plan.title, global_constraints=list(plan.global_constraints),
                    design_doc=plan.design_doc, result_file=plan.result_file,
                    workspace=str(repo.root), git_common_dir=str(repo.common_dir),
                    engine_commit=commit, engine_dirty=dirty, allow_dirty=allow_dirty,
                    project_config={**asdict(project), "workspace": str(repo.root)},
                    tasks_sha256=tasks_sha256, started_at=now(), ended_at=None,
                    status="READY", pause_reason="none", pause_detail="", base_head=baseline.head,
                    base_branch=baseline.branch, base_index_fingerprint=baseline.index_fingerprint,
                    tree_run_start=start, task_order=[t.id for t in plan.tasks],
                    current_task_index=0, current_step="IMPLEMENT", role_overrides={},
                    tasks={t.id: new_task(t.title) for t in plan.tasks}, repair_specs={},
                    in_flight=None, manual_pending=None, post=None, backup_seq=0,
                    final={"seq": 0, "tree": None, "history": []})
                if request_id is not None:
                    self.s["request_id"] = request_id
                    publish_request_binding(
                        binding_path,
                        project=plan.project,
                        request_id=request_id,
                        run_id=self.folder.name,
                        tasks_sha256=tasks_sha256,
                        allow_dirty=allow_dirty,
                        workspace=str(repo.root),
                        created_at=now(),
                    )
                    binding_published = True
                self.save()
            except Exception as exc:
                if not (self.folder / "state.json").exists():
                    if snaps is not None and start is not None:
                        try:
                            repo.git("update-ref", "-d", snaps.prefix + "start", start)
                        except (OSError, subprocess.SubprocessError):
                            pass
                    lock.release()
                if binding_published:
                    raise RequestUnavailable(
                        f"请求绑定已发布但初始状态保存失败，需人工核查 {self.folder.name}"
                    ) from exc
                raise
            self._retire_refs(repo)
            return self.s

    def init(self, path, allow_dirty=False, request_id=None, expected_project=None):
        self.reused = False
        allow_dirty = bool(allow_dirty)
        if request_id is not None:
            validate_request_id(request_id)
        load_config(self.root, self.home)
        payload = path.read_bytes()
        project, plan = validate_tasks(_FrozenInput(payload), self.root, self.home)
        report.validate_plan_utf8(plan)
        if expected_project is not None and project != expected_project:
            raise ValueError("校验期间项目配置发生变化")
        tasks_sha256 = hashlib.sha256(payload).hexdigest()
        if request_id is None:
            return self._init_fresh(path, payload, tasks_sha256, project, plan, allow_dirty, None, None)
        with ExitStack() as stack:
            try:
                binding_path = stack.enter_context(request_lock(self.home, plan.project, request_id))
            except ValueError as exc:
                raise RequestUnavailable(f"请求目录或锁路径不可用，需人工核查：{exc}") from exc
            hit = load_request_binding(
                self.home,
                binding_path,
                project=plan.project,
                request_id=request_id,
                tasks_sha256=tasks_sha256,
                allow_dirty=allow_dirty,
                workspace=str(project.workspace),
                plan=plan,
                read_state=read_state,
                is_link_fn=is_link,
            )
            if hit is not None:
                self.folder, self.s = hit
                self.reused = True
                return self.s
            return self._init_fresh(
                path, payload, tasks_sha256, project, plan, allow_dirty, request_id, binding_path,
            )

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
            abort_reason = None
            if action == "abort":
                if not isinstance(reason, str) or not reason.strip():
                    raise ValueError("中止运行必须说明原因")
                abort_reason = reason.strip()
                try:
                    abort_reason.encode("utf-8")
                except UnicodeEncodeError as exc:
                    raise ValueError("中止原因包含无效 UTF-8 文本") from exc
            if s.get("closing"):
                # 已追加历史时只补收尾。写入之前中断则先复查 I11。
                if s["closing"] == "DONE" and not report.history_contains(
                        self.home, report.record(s, "DONE")):
                    self._attach()
                    s.pop("closing")
                    s["ended_at"] = None
                    s["final"]["tree"] = None
                    s.pop("delivery", None)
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
                return self._finish("ABORTED", abort_reason=abort_reason)
            try:
                self._attach()
                if action == "rollback" or (action == "abort" and rollback):
                    return self._rollback(to_start or rollback, action == "abort",
                                          abort_reason=abort_reason)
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
        if override or why == R.INTERRUPTED or (why == R.NEED_DECISION and start):
            if not (reason or "").strip():
                raise ValueError("必须明确说明理由")
        elif reason is not None:
            raise ValueError("此处不接受理由参数")
        if switching and not start and ("switch" not in allowed or (waiting and runner is None)):
            raise ValueError("当前状态不能切换执行器")
        if not start and not override and why != R.INTERRUPTED and "resume" not in allowed:
            return False
        # 回滚前的 Git 检查可能暂时覆盖暂停原因，恢复后仍须处理原请求。
        if why != R.NEED_DECISION and self.step != "FINAL" and self.task.get("pending_decision"):
            self._tree()
            self._pause(R.NEED_DECISION, self.task["pending_decision"]["request"])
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
            s["post"] = dict(output=pending["output"], switch=switching, error=None, manual=True)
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
            if why == R.NEED_DECISION:
                t = self.task
                pending = t.pop("pending_decision")
                self._event("DECISION", R.OVERRIDE, override_reason=reason.strip(), **pending)
                if pending.get("size_bytes") is not None:
                    t["confirmed_size_bytes"] = pending["size_bytes"]
                if self.step != "IMPLEMENT":
                    if self._at_revision_limit():
                        t["extra_rounds"] += 1
                    t["round"] += 1
            elif why == R.MAX_REVISIONS:
                self.task["round"] += 1
                self.task["extra_rounds"] += 1
            if start == "review" and self.task.get("tested_tree"):
                self.task["force_full_review_tree"] = self.task["tested_tree"]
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
        if not skipped:
            latest = next((e for e in reversed(self.task["history"])
                           if e["step"] == "REVIEW" and e.get("tree") == tree), None)
            if latest and latest.get("delivery_mode") == "on_demand":
                review_prep.verify_review_patch(self, latest)
            # 回到实施但未修改时仍可能沿用测试凭证，放行前一律按审查角色重建必审材料。
            try:
                self._dispatch(verify_tree=tree)
            except OSError as exc:
                raise Blocked(R.REVIEW_BLOCKED, f"无法重建必审材料：{exc}") from exc
        else:
            review_prep.review_base(self)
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
        s.update(current_step=step, pause_reason="none", pause_detail="", post=None)
        self._enter()
        self.save()

    def _need_decision(self, detail, *, size_bytes=None):
        self.task["pending_decision"] = dict(request=detail, size_bytes=size_bytes)
        return self._pause(R.NEED_DECISION, detail)

    def _measure_size(self, tree):
        sizes = self.snap.patch_sizes(self.task["tree_pre"], tree, self.cfg["generated_files"])
        sizes["size_level"] = size_level(sizes["cumulative_diff_bytes"])
        return sizes

    def _at_revision_limit(self):
        t = self.task
        return t["round"] >= 1 + self.cfg["max_revisions"] + t["extra_rounds"]

    def _retry(self, event, failure):
        t = self.task
        event["failure_class"] = failure
        if "size_level" not in event:  # 兼容升级前已发出的审查
            event.update(self._measure_size(event["tree"]))
        reasons = []
        if event.get("design_risk"):
            reasons.append("设计风险：" + event["summary"])
        size = event["cumulative_diff_bytes"]
        confirmed = t.get("confirmed_size_bytes")
        ask_size = event["size_level"] == "high" and (confirmed is None or size >= confirmed + 100_000)
        if ask_size:
            reasons.append(f"累计差异 {size:,} 字节，需人工决定是否继续返工")
        if reasons:
            # 单独处理设计风险时，不能顺带更新已确认的规模。
            return self._need_decision("。".join(reasons), size_bytes=size if ask_size else None)
        if self._at_revision_limit():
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

    def _dispatch(self, *, verify_tree=None):
        s, t = self.s, self.task
        tree = self._tree()
        review = verify_tree is not None or self.step == "REVIEW"
        if verify_tree is not None and tree != verify_tree:
            raise Blocked(R.REVIEW_MUTATED, "放行核验期间现场已变化")
        base = review_prep.review_base(self)
        if review and not self.snap.tree_exists(t["tree_pre"]):
            raise Blocked(R.REVIEW_BLOCKED, f"任务起点快照缺失或损坏：{t['tree_pre']}")
        self._scope(tree)
        if review and tree != t["tested_tree"]:
            return self._run("TEST")
        try:
            body, stats = self.snap.patch(t["tree_pre"], tree, self.cfg["generated_files"])
        except (ValueError, subprocess.CalledProcessError) as exc:
            if review:
                raise Blocked(R.REVIEW_BLOCKED, f"无法生成审查差异：{exc}") from exc
            raise
        degraded = False
        folded_text = ""
        folded_meta = []
        if not review and len(body) > self.cfg["diff_max_bytes"]:
            body = self.repo.git("diff", "--stat", t["tree_pre"], tree)
            stats = b""
            degraded = True
        role = "review" if review else self.step.lower()
        cfg = self.config["roles"][role]
        selection = route(self.config, s["role_overrides"], role)
        name, model = selection["runner"], selection["model"]
        backend = self.config["runners"][name]
        rules = ""
        if (self.repo.root / "AGENTS.md").exists():
            rules = read_design(self.repo.root, "AGENTS.md").decode("utf-8")
        limit = prompt_limit(backend)
        review_mode = "full" if review else None
        incremental = None
        diff_before = t["tree_pre"]
        if review:
            incremental = review_prep.prepare_incremental_review(self, tree, body, stats, base)
            if incremental is not None:
                review_mode = "incremental"
                diff_before = incremental["base_tree"]
                body = incremental["delta_body"]
                stats = incremental["delta_stats"]
        manifest_bytes = None
        copy_dir = None
        workdir = self.repo.root
        copy_before = None
        try:
            if review and backend.get("protocol") == "agy":
                # Windows 超时后残留子进程可能占用副本文件，清理失败不应掩盖本次执行结果。
                copy_dir = TemporaryDirectory(prefix="wb-review-", ignore_cleanup_errors=True)
                try:
                    workdir = self.snap.review_copy(tree, Path(copy_dir.name))
                    if incremental is not None:
                        materials, prompt_files = review_prep.build_agy_incremental_materials(incremental)
                        mat_dir = self.snap.write_review_materials(workdir, materials)
                        if any((workdir / mat_dir / key).read_bytes() != data for key, data in materials.items()):
                            raise ValueError("累计资料校验失败")
                        incremental["material_dir"] = mat_dir
                        incremental["material_files"] = prompt_files
                except (ValueError, OSError, subprocess.CalledProcessError) as exc:
                    raise Blocked(R.REVIEW_BLOCKED, f"审查副本或资料导出失败：{exc}") from exc
            if review and len(body) > self.cfg["diff_max_bytes"]:
                body, stats, folded_text, folded_meta, prompt, digest, manifest_bytes = review_prep.fold_review(
                    self, diff_before, tree, cfg["prompt"], rules, name, backend, limit, body, stats, workdir,
                    incremental=incremental)
            else:
                prompt, digest = context.build(self.root, self.folder, role, cfg["prompt"], s,
                                               self.specs[self.key], self._commands(), body, stats,
                                               rules, incremental=incremental)
                size = len(encode_prompt(prompt, backend))
                if limit is not None and size > limit:
                    if review:
                        body, stats, folded_text, folded_meta, prompt, digest, manifest_bytes = review_prep.fold_review(
                            self, diff_before, tree, cfg["prompt"], rules, name, backend, limit, body, stats, workdir,
                            size, incremental=incremental)
                    else:
                        if not degraded:
                            body = self.repo.git("diff", "--stat", t["tree_pre"], tree)
                            stats = b""
                            prompt, digest = context.build(self.root, self.folder, role, cfg["prompt"], s,
                                                           self.specs[self.key], self._commands(), body, stats, rules)
                            size = len(encode_prompt(prompt, backend))
                        if size > limit:
                            raise Blocked(R.DIFF_LARGE,
                                          f"实施提示词 {size} 字节超过 {name} 上限 {limit} 字节（差异 {len(body)} 字节）")
            if copy_dir is not None:
                copy_before = tree_fingerprint(workdir)
            # 组装提示词时才会读取测试与回归对照日志，完成这一步才可人工放行。
            if verify_tree is not None:
                return
            if self.factory is None:
                return self._pause(R.RUNNER_FAILED, "未传入 Runner 工厂")
            prefix = self._reserve(self.step) + ("_review" if review else "_impl")
            if review:
                review_patch = context.serialize_folded_patch(body, stats, folded_text)
                (self.folder / (prefix + ".patch")).write_bytes(review_patch)
            prompt_file = prefix + "_prompt.md"
            with (self.folder / prompt_file).open("x", encoding="utf-8", newline="\n") as f:
                f.write(prompt)
            output = prefix + (".md" if review else ".log")
            extra_event = {}
            if folded_meta:
                extra_event["folded_files"] = folded_meta
            if review:
                extra_event.update(t.get("tested_size") or self._measure_size(tree))
                extra_event.update(delivery_mode="on_demand" if manifest_bytes else "folded" if folded_meta else "inline",
                                   prompt_bytes=len(encode_prompt(prompt, backend)),
                                   diff_bytes=manifest_bytes or len(review_patch))
                if manifest_bytes:
                    extra_event["patch_sha256"] = hashlib.sha256(review_patch).hexdigest()
                extra_event["review_mode"] = review_mode
                extra_event["review_scope"] = review_prep.current_review_scope(self)
                if incremental is not None:
                    extra_event["review_base_tree"] = incremental["base_tree"]
                    extra_event["review_base_seq"] = incremental["base_seq"]
            event = self._event(self.step, runner=name, requested_model=model, prompt_sha=digest,
                                prompt=prompt_file, output=output, tree=tree, protocol=backend.get("protocol"),
                                **extra_event)
            runner = self.factory(name, backend)
            self._begin(event)
            self._emit("step_start", step=self.step, round=t["round"], runner=name, model=model)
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
                if manifest_bytes:
                    try:
                        event["packet"] = Path(result.packet).relative_to(self.folder).as_posix()
                        raw = checked_path(self.folder, event["packet"]).read_bytes()
                        if not raw.endswith(prompt.encode("utf-8")):
                            raise ValueError("交接包与提示词不一致")
                        event["packet_sha256"] = hashlib.sha256(raw).hexdigest()
                    except (OSError, ValueError) as exc:
                        raise Blocked(R.REVIEW_BLOCKED, f"人工交接包不可用：{exc}") from exc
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
        path = checked_path(self.folder, post["output"])
        failed = not post["switch"] and (event["result"] != "OK" or event.get("exit_code") not in (None, 0))
        request = protocol_error = None
        summary = "未检测到人工修改"
        if self.step == "IMPLEMENT" and not failed:
            # 人工正常交接可以不交回执，已提交的请求在切换执行器前也必须核实。
            self._scope(tree)
            if not (post.get("manual") and not path.exists()):
                try:
                    if not path.is_file():
                        raise ValueError("缺少实施回执文件")
                    result = parse_result(path.read_bytes(), "IMPLEMENT")
                    summary = result["summary"]
                    if result["action"] == "NEED_DECISION":
                        request = summary
                except ValueError as exc:
                    protocol_error = f"实施回执无效：{exc}"
        if failed or protocol_error:
            text = protocol_error or (post["error"] or "") + (context.tail(path) if path.is_file() else "")
            patterns = self.config["runners"][event["runner"]].get("quota_patterns", []) if failed else []
            why = R.QUOTA if any(x.lower() in text.lower() for x in patterns) else R.RUNNER_FAILED
            event.update(result="FAILED", failure_class=why)
            t["interruption"] = text[-500:]
            s["post"] = None
            self._emit("step_end", step=self.step, round=t["round"], runner=event["runner"],
                       model=event["requested_model"], status=f"FAIL ({why})",
                       duration_sec=event["duration_sec"])
            return self._pause(why, text[-500:])
        # 先保存人工请求，收到决定后由 _dispatch 在重新实施前核验驳回凭证。
        if request:
            t.pop("interruption", None)
            s["post"] = None
            event.update(result="PAUSED", failure_class=R.NEED_DECISION, summary=request)
            self._emit("step_end", step=self.step, round=t["round"], runner=event["runner"],
                       model=event["requested_model"], status="PAUSED (need_decision)",
                       duration_sec=event["duration_sec"])
            return self._need_decision(request)
        if post["switch"]:
            if self.step == "REVIEW":
                self._scope(tree)
            s["post"] = None
            self.save()
            return
        # 等待实施或审查返回期间，原驳回凭证可能失效。
        base = review_prep.review_base(self)
        if self.step == "IMPLEMENT":
            if tree == t["last_checked_tree"]:
                s["post"] = None
                event["failure_class"] = R.NO_CHANGES
                self._emit("step_end", step=self.step, round=t["round"], runner=event["runner"],
                           model=event["requested_model"], status="NO_CHANGES",
                           duration_sec=event["duration_sec"])
                return self._pause(R.NO_CHANGES, summary)
            t.pop("interruption", None)
            s["post"] = None
            self._emit("step_end", step=self.step, round=t["round"], runner=event["runner"],
                       model=event["requested_model"], status="OK",
                       duration_sec=event["duration_sec"])
            return self._run("TEST")
        if event.get("review_mode") == "incremental":
            if not base or base[:2] != (event.get("review_base_tree"), event.get("review_base_seq")):
                raise Blocked(R.REVIEW_BLOCKED, "增量审查基准已变化，裁决作废")
        if event.get("delivery_mode") == "on_demand":
            review_prep.verify_review_patch(self, event)
            if event["tree"] != tree or not self.snap.tree_exists(t["tree_pre"]):
                raise Blocked(R.REVIEW_BLOCKED, "按需审查快照缺失或版本不一致")
        try:
            with path.open("rb") as stream:
                if stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raw_bytes = stream.read()
                    review_saved = True
                else:
                    raw_bytes = b""
                    review_saved = False
        except (FileNotFoundError, IsADirectoryError):
            raw_bytes = b""
            review_saved = False
        except PermissionError:
            # Windows 上打开目录报 PermissionError，仅目录视为未保存，其他权限错误不吞掉。
            if path.is_dir():
                raw_bytes = b""
                review_saved = False
            else:
                raise
        request_control = False
        try:
            result = parse_result(raw_bytes, "REVIEW")
        except InvalidVerdict as exc:
            event["raw_verdict"] = exc.verdict
            decision, summary = "BLOCKED", str(exc)
        except ValueError as exc:
            decision, summary = None, str(exc)
        else:
            decision, summary = result["verdict"], result["summary"]
            event["coverage"] = result["coverage"]
            if result["escalate"] == "DESIGN_RISK":
                event["design_risk"] = True
            request_control = result["evidence"] == "REGRESSION"
        event.update(verdict=decision, summary=summary, review_saved=review_saved)
        if review_saved:
            event["output_sha256"] = hashlib.sha256(raw_bytes).hexdigest()
        t["review_seq"] = event["seq"]
        if review_saved:
            t["last_review"] = post["output"]
        s["post"] = None
        if decision == "PASS":
            current = self._tree()
            self._check_review(current)
            self._scope(current)
            t.pop("force_full_review_tree", None)
            self._emit("step_end", step=self.step, round=t["round"], runner=event["runner"],
                       model=event["requested_model"], status="PASS",
                       duration_sec=event["duration_sec"])
            return self._done(current, summary)
        if decision == "REJECT":
            t.pop("force_full_review_tree", None)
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
        if (request_control and self.config["runners"][event["runner"]]["type"] == "subprocess"
                and t.get("retry_evidence_tree") != tree):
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
                        base_tree, base_kind, base_review_seq = regression.select_control_baseline(self, tree, paths)
                    except ValueError as exc:
                        self._emit("note", text=f"跳过自动补测：{exc}，已保留当前测试凭证")
                        event["summary"] = f"{summary}（{exc}）"
                        return self._pause(why, event["summary"])
                if not base_tree:
                    self._emit("note", text="跳过自动补测：无可对照的旧实现基准，已保留当前测试凭证")
                    event["summary"] = f"{summary}（无可对照旧实现基准，未自动补测）"
                    return self._pause(why, event["summary"])
                event["evidence_retry"] = paths
                t.update(retry_evidence_tree=tree, retry_tests=paths,
                         retry_base_tree=base_tree, retry_base_kind=base_kind,
                         retry_base_review_seq=base_review_seq)
                base_note = regression.baseline_label(base_kind, base_review_seq)
                self._emit("note", text=f"自动补测：审查请求回归对照证据（基准：{base_note}）")
                return self._run("TEST")
        self._pause(why, summary)

    _baseline_label = staticmethod(regression.baseline_label)

    def _find_last_rejected(self):
        return regression.find_last_rejected(self.task)

    def _control_blocked(self, event, reason):
        detail = f"回归对照未通过：{reason}"
        event.update(result="PAUSED", failure_class=R.REVIEW_BLOCKED, summary=detail)
        return self._pause(R.REVIEW_BLOCKED, detail)

    def _tests(self, final):
        target = self.s["final"] if final else self.task
        if final:
            target["tree"] = None
            self.s.pop("delivery", None)
        else:
            review_prep.review_base(self)
            target.update(tested_tree=None, evidence=[])
        self.save()
        before = self._tree()
        if final and before != self.base_final:
            return self._final_failed(before, "回归开始前现场已偏移")
        sizes = {}
        if not final:
            self._scope(before)
            sizes = self._measure_size(before)
            if sizes["size_level"] != "high":
                target.pop("confirmed_size_bytes", None)
        prefix = self._reserve(self.step)
        event = self._event(self.step, tests=[], tree=before, **sizes)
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
            result_file = self.s.get("result_file")
            if result_file is not None:
                try:
                    raw = self.snap.read_blob(current, result_file, max_bytes=report.RESULT_MAX_BYTES)
                    payload = report.parse_strict_json_object(raw)
                except (ValueError, subprocess.CalledProcessError) as exc:
                    event["result"] = "FAILED"
                    event["failure_class"] = R.FINAL_FAILED
                    self._emit("step_end", step="FINAL", round=None, suite="result",
                               status="FAIL", duration_sec=0)
                    return self._final_failed(current, f"结果交付校验失败：{exc}")
                self.s["delivery"] = {
                    "result_file": result_file,
                    "final_tree": current,
                    "payload": payload,
                }
            else:
                self.s.pop("delivery", None)
            target["tree"] = current
            return self._finish("DONE")
        # 全部测试套件通过后清理旧 failed_log 引用（保留历史事件与日志文件），避免后续驳回返工带入失效失败日志。
        target.pop("failed_log", None)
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
                    base_tree, base_kind, base_review_seq = regression.select_control_baseline(self, before, paths)
                except ValueError as exc:
                    return self._control_blocked(event, exc)
                if not base_tree:
                    return self._control_blocked(event, "无可对照的旧实现基准")
                target.update(retry_base_tree=base_tree, retry_base_kind=base_kind,
                              retry_base_review_seq=base_review_seq)
                self.save()
                base_note = regression.baseline_label(base_kind, base_review_seq)
                self._emit("note", text=f"恢复补测基准：{base_note}")
        if paths:
            try:
                if not regression.run_control(self, event, test, prefix, before, paths,
                                              base_tree, base_kind, base_review_seq,
                                              run_test_fn=run_test):
                    return
            except (ValueError, OSError, subprocess.SubprocessError) as exc:
                return self._control_blocked(event, exc)
        target.update(tested_tree=before, tested_size=sizes, retesting=False, evidence=event["tests"])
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
            s["post"] = dict(output=f"{name}/manual", switch=False, error=None, manual=True)
        self._run("IMPLEMENT")

    def _rollback(self, to_start, abort, abort_reason=None):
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
            return self._finish("ABORTED", abort_reason=abort_reason)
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

    def _finish(self, target, abort_reason=None):
        s = self.s
        if not s.get("closing"):
            updates = dict(closing=target, ended_at=now(), in_flight=None, manual_pending=None)
            if target == "ABORTED" and abort_reason is not None:
                updates["abort_reason"] = abort_reason
            s.update(updates)
            self.save()
        report.atomic_write(self.folder / "summary.md", report.summary(s, target))
        report.append_once(self.home, report.record(s, target))
        s.update(status=target, pause_reason="none", pause_detail="")
        s.pop("closing")
        self.save()
        self.lock.release()
        return s
