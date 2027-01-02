import json
import re
import stat
import tomllib
from pathlib import Path, PureWindowsPath

from .models import Plan, Project, Task

ENGINE_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_HOME = Path.home() / ".agent-workbench"
SCHEMA = json.loads((ENGINE_ROOT / "schema/tasks.v1.schema.json").read_bytes())


def resolve_home(home: Path | None = None) -> Path:
    base = Path.home() / ".agent-workbench" if home is None else Path(home)
    return base.resolve()


def _require(ok, message):
    if not ok:
        raise ValueError(message)


def _name(value):
    _require(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", value)
             and not PureWindowsPath(value).is_reserved(), f"非法标识符 {value!r}")
    return value


def _names(mapping):
    _require(isinstance(mapping, dict) and mapping, "配置表不能为空")
    _require(len({_name(k).casefold() for k in mapping}) == len(mapping), "名称大小写冲突")


def _relative(value, pattern=False):
    _require(isinstance(value, str) and value.strip() and not re.search(r'[\\:\x00-\x1f]', value),
             f"非法相对路径 {value!r}")
    if not pattern:
        _require("*" not in value and not value.endswith("/"), f"必须是文件路径 {value}")
    parts = value.removesuffix("/").split("/")
    _require(all(p.casefold() not in ("", ".", "..", ".git") and not p.endswith((" ", "."))
                 and not PureWindowsPath(p).is_reserved() for p in parts), f"非法路径组件 {value}")


def validate_result_file(value: str) -> str:
    """校验声明的交付结果文件路径：仅限规范 POSIX .json 相对路径，拒绝通配及敏感名称。"""
    _require(isinstance(value, str) and bool(value) and value == value.strip(), f"非法结果文件路径 {value!r}")
    _relative(value)
    _require(not any(ch in value for ch in "*?[]"), f"结果文件路径不允许通配符 {value!r}")
    parts = value.split("/")
    filename = parts[-1]
    _require(filename.endswith(".json") and len(filename) > len(".json"),
             f"结果文件路径必须以 .json 结尾 {value!r}")
    for part in parts:
        seg = part.casefold()
        stem = seg[:-5] if seg.endswith(".json") else seg
        _require(
            not seg.startswith(".env")
            and "credential" not in seg
            and stem not in ("secret", "secrets", ".secret", ".secrets")
            and not seg.startswith(("secret.", "secrets.", "secret_", "secrets_", "secret-", "secrets-")),
            f"结果文件路径不允许敏感或凭据名称 {value!r}",
        )
    return value


def matches(pattern: str, path: str) -> bool:
    pieces = re.split(r"(\*\*/|\*\*|\*)", pattern)
    tokens = {"**/": r"(?:.*/)?", "**": ".*", "*": "[^/]*"}
    regex = "".join(tokens.get(p, re.escape(p)) for p in pieces)
    if pattern.endswith("/"):
        regex += ".+"
    return re.fullmatch(regex, path, re.DOTALL) is not None


def is_link(info):
    # Windows 目录联接点并不总被 is_symlink 标记。
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def checked_path(root: Path, name: str) -> Path:
    """逐级检查实际要读取或写入的路径，避免通过父级链接越出工作区。"""
    _relative(name)
    path = root
    for part in name.split("/"):
        path /= part
        try:
            info = path.lstat()
        except FileNotFoundError:
            break
        if is_link(info):
            raise ValueError(f"拒绝操作链接或联接点 {path}")
        if path != root / name and not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"父路径不是目录 {path}")
    return root / name


def is_sensitive_file(path: str) -> bool:
    name = Path(path).name.casefold()
    return ((name.startswith(".env") and name != ".env.example") or
            name.startswith("credentials") or name.endswith((".pem", ".key", ".p12", ".pfx")))


def read_design(workspace: Path, name: str) -> bytes:
    _require(not is_sensitive_file(name), "方案文档不允许敏感文件")
    path = checked_path(workspace, name)
    _require(path.is_file(), f"方案文件不存在 {name}")
    return path.read_bytes()


def _table(path):
    with path.open("rb") as f:
        return tomllib.load(f)


def _merge(base: dict, override: dict) -> dict:
    """按表递归合并本地覆盖配置，非字典值直接替换。"""
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _argv(value, allow_empty=False):
    _require(isinstance(value, list) and (value or allow_empty)
             and all(isinstance(x, str) and x.strip() for x in value), f"参数数组不合法 {value!r}")
    return tuple(value)


def _number(value, minimum=1):
    _require(type(value) is int and value >= minimum, f"须为不小于 {minimum} 的整数")
    return value


def check_model(value):
    _require(isinstance(value, str) and
             (not value or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/+-]*", value)),
             f"非法模型标识 {value!r}")


def load_config(root: Path = ENGINE_ROOT, home: Path | None = None):
    cfg = _table(Path(root) / "config.toml")
    # 预审策略只信任本机私有配置，仓库不能提供默认规则或例外。
    cfg.pop("preflight", None)
    local = resolve_home(home) / "config.local.toml"
    try:
        info = local.lstat()
    except FileNotFoundError:
        info = None
    if info is not None:
        _require(not is_link(info) and stat.S_ISREG(info.st_mode), "本地配置文件不合法")
        cfg = _merge(cfg, _table(local))
    runners, roles = cfg.get("runners"), cfg.get("roles")
    _names(runners)
    _require(isinstance(roles, dict) and set(roles) == {"implement", "review"}, "角色配置错误")
    for name, runner in runners.items():
        _require(isinstance(runner, dict), f"无效 Runner {name}")
        check_model(runner.get("default_model", ""))
        if "prompt_max_bytes" in runner:
            _number(runner["prompt_max_bytes"])
        if runner.get("type") == "manual":
            continue
        _require(runner.get("type") == "subprocess", f"未知 Runner 类型 {name}")
        cmd = _argv(runner.get("cmd"), True)
        model_args = _argv(runner.get("model_args"), True)
        args = runner.get("step_args")
        _require(isinstance(args, dict) and set(args) == set(roles), f"步骤参数缺失 {name}")
        for step in args.values():
            _argv(step, True)
            _require(not any(re.search("[{}]", arg) for arg in step), f"步骤参数含未知占位符 {name}")
        protocol = runner.get("protocol")
        _require(protocol in (None, "codex", "agy"), f"未知模型协议 {name}")
        mode = runner.get("output_mode")
        if protocol == "agy":
            _require(mode == "stdout", "agy 需要 stream-json 标准输出")
        _require(mode in ("stdout", "final_file"), f"输出模式不合法 {name}")
        _argv(runner.get("quota_patterns", []), True)
        for arg in model_args:
            _require(not re.search("[{}]", arg.replace("{model}", "")), f"模型参数含未知占位符 {name}")
        if not cmd:
            continue
        _require(cmd.count("{model_args}") == cmd.count("{step_args}") == 1,
                 f"缺少独立的参数占位符 {name}")
        _require(sum(x.count("{final_file}") for x in cmd) == int(mode == "final_file"),
                 f"最终文件占位符与输出模式不符 {name}")
        for x in cmd:
            rest = "" if x in ("{model_args}", "{step_args}") else x.replace("{final_file}", "")
            _require(not re.search("[{}]", rest), f"未知占位符 {x}")
        _require(not model_args or sum(x.count("{model}") for x in model_args) == 1,
                 f"模型参数错误 {name}")
    for name, role in roles.items():
        _require(isinstance(role, dict) and set(role) == {"runner", "model", "prompt", "timeout_sec"},
                 f"角色字段不合法 {name}")
        runner = runners.get(_name(role["runner"]))
        _require(runner and runner.get("cmd", True), f"Runner 未启用 {name}")
        check_model(role["model"])
        _number(role["timeout_sec"])
        _relative(role["prompt"])
        if runner["type"] == "subprocess" and role["model"]:
            _require(runner["model_args"], f"Runner 无法选择模型 {name}")
    profiles = cfg.get("profiles", {})
    _require(isinstance(profiles, dict), "无效角色组合")
    for name, pair in profiles.items():
        _name(name)
        _require(isinstance(pair, dict) and set(pair) == set(roles), f"角色组合不完整 {name}")
        for role, choice in pair.items():
            _require(isinstance(choice, dict) and set(choice) == {"runner", "model"},
                     f"无效角色组合 {name}.{role}")
            _require(_name(choice["runner"]) in runners, f"未知执行器 {name}.{role}")
            check_model(choice["model"])
    return cfg


def load_project(name: str, root: Path = ENGINE_ROOT, home: Path | None = None) -> Project:
    root = Path(root).resolve()
    data_home = resolve_home(home)
    data = _table(checked_path(data_home, f"projects/{_name(name)}.toml"))
    _require(set(data) == set(Project.__annotations__) and data["name"] == name, "项目配置字段或名称错误")
    _require(isinstance(data["workspace"], str), "工作区应为绝对路径")
    path = Path(data["workspace"])
    _require(path.is_absolute() and path.is_dir(), "工作区必须是存在的绝对目录")
    workspace = path.resolve()
    _require(not workspace.is_relative_to(root) and not root.is_relative_to(workspace),
             "项目与引擎目录不能彼此嵌套")
    _require(not workspace.is_relative_to(data_home) and not data_home.is_relative_to(workspace),
             "项目与数据目录不能彼此嵌套")
    suites = data["test_suites"]
    _names(suites)
    final = _argv(data["final_suites"])
    default = _name(data["default_suite"])
    _require(default in suites and set(final) <= suites.keys() and len(final) == len(set(final)),
             "套件缺失或重复")
    generated = _argv(data["generated_files"], True)
    for pattern in generated:
        _relative(pattern, pattern=True)
    return Project(name, workspace, _number(data["max_revisions"], 0),
                   _number(data["test_timeout_sec"]), _number(data["untracked_max_mb"]),
                   _number(data["diff_max_bytes"]), generated, default, final,
                   {k: _argv(v) for k, v in suites.items()})


def _validate_shape(value, schema, location="tasks.json"):
    """只解释本项目 Schema 用到的结构和约束，业务语义交给 parse_tasks。"""
    if "const" in schema:
        _require(value == schema["const"], f"{location} 版本错误")
    elif schema["type"] == "object":
        _require(isinstance(value, dict), f"{location} 应为对象")
        props = schema["properties"]
        _require(set(schema["required"]) <= value.keys() <= props.keys(), f"{location} 字段缺失或未知")
        for k, v in value.items():
            _validate_shape(v, props[k], f"{location}.{k}")
    elif schema["type"] == "array":
        _require(isinstance(value, list) and len(value) >= schema["minItems"], f"{location} 数组无效")
        for i, item in enumerate(value):
            _validate_shape(item, schema["items"], f"{location}[{i}]")
    elif schema["type"] == "string":
        _require(isinstance(value, str) and re.search(schema["pattern"], value),
                 f"{location} 字符串无效")
    else:
        raise ValueError(f"不支持的 Schema 类型 {location}")


def parse_tasks(data: dict, project: Project) -> Plan:
    _validate_shape(data, SCHEMA)
    _require(data["project"] == project.name, "项目不匹配")
    if "design_doc" in data:
        _relative(data["design_doc"])
    result_file = data.get("result_file")
    if result_file is not None:
        validate_result_file(result_file)
    tasks = []
    ids = set()
    for raw in data["tasks"]:
        ident = raw["id"]
        _require(ident not in ids and re.fullmatch(r"T[1-9][0-9]*", ident), f"任务编号错误 {ident}")
        ids.add(ident)
        for pattern in raw["allowed_files"]:
            _relative(pattern, pattern=True)
        suite = raw.get("test_suite", project.default_suite)
        _require(suite in project.test_suites, f"未知套件 {suite}")
        args = raw.get("test_args", [])
        for arg in args:
            _require(re.fullmatch(r"[A-Za-z0-9_./:=\-\[\]]+", arg), f"非法测试参数 {arg!r}")
            if not arg.startswith("-"):
                _relative(arg)
            if "=" in arg:
                _relative(arg.split("=", 1)[1])
        regression = raw.get("regression_tests", [])
        for path in regression:
            _relative(path)
            _require(any(matches(pattern, path) for pattern in raw["allowed_files"]),
                     f"对照测试文件不在任务范围内 {path}")
        tasks.append(Task(ident, raw["title"], raw["goal"], tuple(raw["allowed_files"]),
                          tuple(raw["acceptance"]), suite, tuple(args), tuple(regression)))
    if result_file is not None:
        _require(any(result_file in task.allowed_files for task in tasks),
                 f"结果文件必须逐字列在某一任务的 allowed_files 中 {result_file}")
    return Plan(project.name, data["title"], tuple(data["global_constraints"]), tuple(tasks),
                data.get("design_doc"), result_file)


def validate_tasks(path: Path, root: Path = ENGINE_ROOT, home: Path | None = None) -> tuple[Project, Plan]:
    data = json.loads(path.read_text(encoding="utf-8"))
    _require(isinstance(data, dict), "任务单应为对象")
    project = load_project(data.get("project"), root, home=home)
    plan = parse_tasks(data, project)
    if plan.design_doc:
        read_design(project.workspace, plan.design_doc)
    return project, plan
