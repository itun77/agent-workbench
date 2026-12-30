"""只读规划预审，不创建运行或改变初始化条件。"""

import hashlib
import json
import shutil
import stat
import subprocess
from datetime import datetime
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp

from .config import checked_path, is_link, load_config, load_project, parse_tasks
from .git_ops import Repository, Snapshots, tree_fingerprint
from .models import Blocked
from .report import RESULT_MAX_BYTES, atomic_write, validate_plan_utf8
from .runners import encode_prompt, parse_report, prompt_limit, route


def _digest(data):
    return hashlib.sha256(data).hexdigest() if data is not None else None


def _norm_text_bytes(raw: bytes) -> bytes:
    return raw.removeprefix(b"\xef\xbb\xbf").replace(b"\r\n", b"\n").replace(b"\r", b"\n").strip()


def _privacy_filter(config):
    section = config.get("preflight")
    policy = section.get("privacy") if isinstance(section, dict) else None
    fields = ("exact_names", "prefixes", "suffixes", "contains", "allow_names")
    if not isinstance(policy, dict) or not policy or policy.keys() - set(fields):
        raise ValueError("请在 config.local.toml 的 [preflight.privacy] 配置有效的预审隐私规则")

    def values(key):
        items = policy.get(key, [])
        if not isinstance(items, list) or any(not isinstance(v, str) or not v.strip() for v in items):
            raise ValueError("预审隐私规则应为非空字符串组成的数组")
        return tuple(v.casefold() for v in items)

    exact, prefixes, suffixes, contains, allowed = map(values, fields)
    if not (exact or prefixes or suffixes or contains):
        raise ValueError("预审隐私规则缺少拦截条件")

    def is_private(path):
        # 例外只适用于当前路径段，不能放行整个子树中的其他敏感名称。
        for part in Path(path).parts:
            name = part.casefold()
            if name not in allowed and (name in exact or name.startswith(prefixes) or name.endswith(suffixes)
                                        or any(piece in name for piece in contains)):
                return True
        return False

    return is_private


def _read_input(path, *, is_private, local_config, optional=False):
    # resolve 会先跟随父目录联接点，必须沿用户给出的路径逐级检查。
    path = Path.cwd() / path
    if is_private(path):
        raise ValueError("不能使用敏感路径作为预审材料")
    try:
        for part in (*reversed(path.parents), path):
            info = part.lstat()
            if is_link(info):
                raise ValueError("拒绝读取经过链接或联接点的预审材料")
    except FileNotFoundError as exc:
        if optional:
            return None
        raise ValueError(f"文件不存在 {path}") from exc
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"需要普通文件 {path.name}")
    if path.samefile(local_config):
        raise ValueError("本机私有配置不能用作预审材料")
    if info.st_size > RESULT_MAX_BYTES:
        raise ValueError(f"预审材料超过大小上限 {RESULT_MAX_BYTES} 字节")
    with path.open("rb") as stream:
        data = stream.read(RESULT_MAX_BYTES + 1)
    if len(data) > RESULT_MAX_BYTES:
        raise ValueError(f"预审材料超过大小上限 {RESULT_MAX_BYTES} 字节")
    return data


def _save_failed_artifacts(parent, output):
    candidates = []
    for path in (output, output.with_suffix(".stdout.log"), output.with_suffix(".stderr.log")):
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if not is_link(info) and stat.S_ISREG(info.st_mode) and info.st_size:
            candidates.append(path)
    if not candidates:
        return None
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-")
    folder = Path(mkdtemp(dir=parent, prefix=f"failed-{stamp}"))
    for src in candidates:
        shutil.copyfile(src, folder / src.name)
    return folder


def _reviewer(config, profile):
    choice = {}
    if profile is not None:
        pair = config.get("profiles", {}).get(profile)
        if not pair:
            raise ValueError(f"未定义角色组合 {profile}")
        choice = pair["review"]
    selected = route(config, {}, "review", **choice)
    backend = config["runners"][selected["runner"]]
    if backend["type"] != "subprocess":
        raise ValueError("预审不支持 GUI 人工交接，请用 --profile 选择自动审查组合")
    # 预审副本没有 .git，保留原有只读沙箱和临时会话参数。
    if backend.get("protocol") == "codex" and "exec" in backend["cmd"]:
        steps = backend["step_args"]
        if "--skip-git-repo-check" not in steps["review"]:
            backend = dict(backend, step_args={**steps, "review": [*steps["review"], "--skip-git-repo-check"]})
    return selected, backend


def _project_files(project, plan, read_input):
    design = read_input(project.workspace / plan.design_doc) if plan.design_doc else None
    rules = read_input(project.workspace / "AGENTS.md", optional=True)
    return design, rules


def _materials(root, project, plan, tasks, requirements, design, rules):
    tests = {"任务": {t.id: [*project.test_suites[t.test_suite], *t.test_args] for t in plan.tasks},
             "最终回归": {s: project.test_suites[s] for s in project.final_suites}}
    commands = json.dumps(tests, ensure_ascii=False, sort_keys=True)
    coverage = ("已提供原始需求，核实范围见报告" if requirements else
                "未提供独立需求，仅按设计文档核对其明确列出的需求" if design else
                "未核实（未提供原始需求或设计依据）")
    parts = [checked_path(root, "prompts/preflight.md").read_text(encoding="utf-8"),
             "任务单", json.dumps(tasks, ensure_ascii=False, indent=2), "测试命令", commands, "需求覆盖  " + coverage]
    for name, data in (("原始需求", requirements), ("设计文档", design), ("项目规则", rules)):
        if data is not None:
            parts.extend([name, data.decode("utf-8-sig")])
    sources = dict(requirements_sha256=_digest(requirements),
                   design_sha256=_digest(design), rules_sha256=_digest(rules), tests_sha256=_digest(commands.encode()))
    return "\n\n".join(parts) + "\n", coverage, sources


def run_preflight(root, home, factory, file, requirements=None, profile=None):
    config = load_config(root, home)
    is_private = _privacy_filter(config)
    read_input = partial(_read_input, is_private=is_private, local_config=home / "config.local.toml")
    payload = read_input(file)
    try:
        tasks = json.loads(payload.decode("utf-8"))
    except RecursionError as exc:
        raise ValueError("任务单 JSON 嵌套过深") from exc
    if not isinstance(tasks, dict):
        raise ValueError("任务单应为对象")
    project = load_project(tasks.get("project"), root, home)
    plan = parse_tasks(tasks, project)
    validate_plan_utf8(plan)
    selected, backend = _reviewer(config, profile)
    request = read_input(requirements) if requirements is not None else None
    design, rules = _project_files(project, plan, read_input)
    if design is not None:
        if not design.decode("utf-8-sig").strip():
            raise ValueError("设计文档为空")
        if _norm_text_bytes(design) == _norm_text_bytes(payload):
            raise ValueError("设计文档不能与任务单相同")
    if request is not None:
        if not request.decode("utf-8-sig").strip():
            raise ValueError("原始需求文件为空")
        norm_req = _norm_text_bytes(request)
        if norm_req == _norm_text_bytes(payload):
            raise ValueError("原始需求不能与任务单相同")
        if design is not None and norm_req == _norm_text_bytes(design):
            raise ValueError("原始需求不能与设计文档相同")
    prompt, coverage, sources = _materials(root, project, plan, tasks, request, design, rules)
    sources["tasks_sha256"] = _digest(payload)
    limit = prompt_limit(backend)
    size = len(encode_prompt(prompt, backend))
    if limit is not None and size > limit:
        raise ValueError(f"预审材料 {size} 字节超过执行器上限 {limit} 字节，未截断或发送")

    repo = Repository(project.workspace)
    baseline = repo.baseline()
    stale = "预审材料或工作区已变化，请重新预审"

    def check_inputs():
        try:
            repo.check(baseline)
            if (load_config(root, home).get("preflight") != config.get("preflight") or
                    read_input(file) != payload or
                    (requirements is not None and read_input(requirements) != request) or
                    load_project(project.name, root, home) != project or
                    _project_files(project, plan, read_input) != (design, rules)):
                raise ValueError("输入与原始材料不一致")
        except (Blocked, OSError, ValueError) as exc:
            raise ValueError(f"{stale}：{exc}") from exc

    parent = checked_path(home, "preflights")
    parent.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=parent, prefix="tmp-") as tmp:
        temp = Path(tmp)
        snapshots = Snapshots(repo, temp, project.untracked_max_mb, preflight_private=is_private)
        try:
            tree = snapshots.snapshot()
        except Blocked as exc:
            raise ValueError(f"无法创建预审快照：{exc}") from exc
        if plan.result_file is not None and snapshots.path_exists_in_tree(tree, plan.result_file):
            raise ValueError(f"起始快照已存在声明的结果文件 {plan.result_file}")
        workdir = snapshots.review_copy(tree, temp)
        check_inputs()
        # 只比对同时出现在提示词和副本中的材料，允许 Git 检出时转换换行符。
        inputs = [(file.resolve(), payload), (repo.root / "AGENTS.md", rules)]
        if requirements is not None:
            inputs.append((requirements.resolve(), request))
        if plan.design_doc:
            inputs.append((repo.root / plan.design_doc, design))
        for path, data in inputs:
            if path.is_relative_to(repo.root):
                copy = workdir / path.relative_to(repo.root)
                if copy.is_file() and (data is None or
                        copy.read_bytes().replace(b"\r\n", b"\n") != data.replace(b"\r\n", b"\n")):
                    raise ValueError(stale)
        before = tree_fingerprint(workdir)
        output = temp / "answer.md"
        runner = factory(selected["runner"], backend)
        try:
            run = runner.run(prompt, workdir, output, selected["model"], config["roles"]["review"]["timeout_sec"],
                             "REVIEW")
            if run.status != "OK" or run.exit_code not in (0, None):
                raise ValueError(run.error or run.status)
            if not workdir.is_dir() or tree_fingerprint(workdir) != before:
                raise ValueError("预审副本被修改，结果作废")
            if not checked_path(temp, output.name).is_file():
                raise ValueError("执行器未生成预审答复")
            raw = output.read_bytes()
            body, result = parse_report(raw, "REVIEW")
            if result["escalate"] != "NONE" or result["evidence"] != "NONE":
                raise ValueError("预审不允许触发实施阶段的升级或补测")
        except (OSError, ValueError, subprocess.SubprocessError, RecursionError) as exc:
            saved = _save_failed_artifacts(parent, output)
            hint = f"（诊断记录 {saved}）" if saved is not None else ""
            brief = str(exc).strip()[:300].splitlines()
            reason = brief[0] if brief else type(exc).__name__
            raise ValueError(f"预审执行失败：{reason}{hint}") from exc
        try:
            current = snapshots.snapshot()
        except (Blocked, OSError, ValueError) as exc:
            raise ValueError(f"{stale}：{exc}") from exc
        if current != tree:
            raise ValueError(stale)
        check_inputs()

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-")
    header = f"项目  {project.name}    任务  {len(plan.tasks)} 项\n需求覆盖  {coverage}"
    folder = Path(mkdtemp(dir=parent, prefix=f"review-{stamp}"))
    report = folder / "report.md"
    content = f"# 任务单预审\n\n{header}\n\n{raw.decode('utf-8-sig')}\n"
    atomic_write(report, content)
    verdict = result["verdict"]
    if result["coverage"] == "FULL":
        receipt = dict(project=project.name, workspace=str(repo.root), tree=tree, **sources,
                       created_at=datetime.now().astimezone().isoformat(timespec="seconds"),
                       **selected, actual_model=run.actual_model, **result, report_sha256=_digest(content.encode()))
        atomic_write(folder / "receipt.json", json.dumps(receipt, ensure_ascii=False, indent=2) + "\n")
    verdict_label = f"{verdict}（未完整覆盖）" if verdict == "REJECT" and result["coverage"] != "FULL" else verdict
    text = f"── PLAN REVIEW ──\n{header}\n\n{body}\n\n结论  {verdict_label}  {result['summary']}\n完整报告  {report}\n"
    return (0 if verdict == "PASS" else 2), text
