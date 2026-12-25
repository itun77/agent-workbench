import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import time
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from .config import check_model
from .context import tail
from .git_ops import child_env

ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*?(?:\x07|\x1b\\))")

AGY_REVIEW_SETTINGS = {
    "agentMode": "",
    "toolPermission": "request-review",
    "allowNonWorkspaceAccess": False,
    "permissions": {
        "deny": ["write_file(*)", "command(*)", "mcp(*)", "read_url(*)", "execute_url(*)"],
    },
}

# agy 的 init.tools 与运行时 step_update.tool_name 命名并不完全一致（如 view_file 与 read_file），
# 显式维护只读白名单与写入工具集合作为 stream-json 绊线审计。
AGY_READONLY_TOOLS = frozenset({
    "read_file", "view_file", "list_dir", "find_by_name", "grep_search",
    "read_resource", "list_resources", "list_permissions", "list_plugin_accounts",
})

AGY_WRITE_TOOLS = frozenset({
    "edit_file", "write_file", "write_to_file", "replace_file_content",
    "multi_replace_file_content", "sed_file", "notebook_edit", "delete_knowledge",
})

# agy stream-json 单消息在约 191.5 KB 处静默截断，默认预留 UTF-8 与 JSON 封装余量。
AGY_PROMPT_MAX_BYTES = 180000


def prompt_limit(backend):
    limit = backend.get("prompt_max_bytes")
    if limit is not None:
        return limit
    if backend.get("protocol") == "agy":
        return AGY_PROMPT_MAX_BYTES
    return None


def encode_prompt(prompt: str, backend: dict) -> bytes:
    """按执行器协议序列化实际送往子进程的 UTF-8 字节，保证预算与发送口径一致。"""
    if backend.get("protocol") == "agy":
        return (json.dumps({"event": "user", "message": {"content": prompt}},
                           ensure_ascii=False) + "\n").encode("utf-8")
    return prompt.encode("utf-8")


@dataclass
class RunResult:
    status: Literal["OK", "FAILED", "WAITING_MANUAL"]
    exit_code: int | None
    output_file: Path
    duration_sec: float
    error: str | None = None
    actual_model: str | None = None
    packet: Path | None = None


class Runner(Protocol):
    def run(self, prompt: str, workdir: Path, output_file: Path,
            model: str, timeout_sec: int, step: Literal["IMPLEMENT", "REVIEW"]) -> RunResult: ...


def route(config, overrides, role, runner=None, model=None):
    defaults = config["roles"][role]
    previous = overrides.get(role, defaults)
    name = previous["runner"] if runner is None else runner
    backend = config["runners"].get(name)
    if not backend or not backend.get("cmd", True):
        raise ValueError(f"Runner 未启用 {name}")
    if model is None:
        model = (previous["model"] if name == previous["runner"]
                 else backend.get("default_model", ""))
    check_model(model)
    if backend["type"] == "subprocess" and model and not backend["model_args"]:
        raise ValueError(f"{name} 不支持指定模型")
    return {"runner": name, "model": model}


_COVERAGE_LINE_RE = re.compile(r"^[ \t]*COVERAGE:[ \t]*(.*?)[ \t]*$")
_COVERAGE_FULL_RE = re.compile(r"COVERAGE:[ \t]*FULL[ \t]*")


def _review_lines(text):
    # 原始字节用于回执摘要，解析裁决和覆盖声明时统一按三种换行边界拆分。
    clean = ANSI.sub("", text).removeprefix("\ufeff").replace("\r\n", "\n")
    return clean.replace("\r", "\n").rstrip().split("\n")


def verdict(text):
    lines = _review_lines(text)
    if len(lines) >= 2:
        decision = re.fullmatch(r"VERDICT:[ \t]*(PASS|REJECT|BLOCKED)[ \t]*", lines[-2])
        summary = re.fullmatch(r"SUMMARY:[ \t]*(\S[^\r\n]*)", lines[-1])
        if decision and summary:
            return decision[1], summary[1]
    return None, None


def coverage(text):
    """解析独立覆盖声明行 COVERAGE: FULL（须紧邻 PASS/REJECT 的 VERDICT 之前且唯一）。"""
    lines = _review_lines(text)
    if len(lines) < 2:
        return "missing"
    decision = re.fullmatch(r"VERDICT:[ \t]*(PASS|REJECT|BLOCKED)[ \t]*", lines[-2])
    summary = re.fullmatch(r"SUMMARY:[ \t]*(\S[^\r\n]*)", lines[-1])
    if not (decision and summary):
        return "missing"
    found = [(i, m.group(1)) for i, line in enumerate(lines)
             if (m := _COVERAGE_LINE_RE.match(line))]
    if not found:
        return "missing"
    if len(found) > 1:
        values = {val for _, val in found}
        return "conflict" if len(values) > 1 else "duplicate"
    idx, _ = found[0]
    if decision[1] not in ("PASS", "REJECT") or idx != len(lines) - 3:
        return "misplaced"
    if not _COVERAGE_FULL_RE.fullmatch(lines[idx]):
        return "incomplete"
    return "full"


def stop_tree(proc, diagnostics):
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                       stdout=diagnostics, stderr=diagnostics, check=True, timeout=10)
    else:
        os.killpg(proc.pid, signal.SIGKILL)
    proc.wait(timeout=5)


def codex_model(path: Path):
    # 只读 CLI 启动头，用户提示、工具输出和模型回复均不能充当版本证据。
    with path.open("rb") as stream:
        lines = stream.read(8192).decode("utf-8", errors="replace").splitlines()
    for i, line in enumerate(lines[:12]):
        if line.startswith("OpenAI Codex v") and lines[i + 1:i + 2] == ["--------"]:
            for header in lines[i + 2:i + 20]:
                if header == "--------":
                    break
                match = re.fullmatch(r"model: ([A-Za-z0-9][A-Za-z0-9._:/+-]*)", header)
                if match:
                    return match[1]
            break
    return None


def _is_agy_deny_error(update):
    if update.get("state") != "ERROR":
        return False
    info = update.get("tool_info")
    if not isinstance(info, dict) or info.get("output"):
        return False
    err = info.get("error")
    if not isinstance(err, dict) or err.get("type") != "TOOL_ERROR":
        return False
    # message 会原样嵌入命令行，需同时校验 agy 权限检查器固定的前缀与拒绝说明
    msg = err.get("message")
    return (isinstance(msg, str) and msg.startswith("permission check failed for ")
            and "Matches user-configured deny rule" in msg)


def agy_result(stdout, output, step="IMPLEMENT"):
    model = result = None
    review = step.upper() == "REVIEW"
    with stdout.open(encoding="utf-8") as stream:
        for line in stream:
            if not line.strip():
                continue
            item = json.loads(line)
            if not isinstance(item, dict):
                raise ValueError("无效 agy 事件")
            if item.get("denied_actions"):
                raise ValueError(f"agy 存在被拒绝的动作 {item['denied_actions']}")
            if item.get("event") == "init":
                init = item.get("init")
                if isinstance(init, dict) and init.get("model"):
                    model = init["model"]
                    check_model(model)
            elif item.get("event") == "step_update":
                update = item.get("step_update")
                if review and isinstance(update, dict):
                    if update.get("subagent_info") is not None or item.get("subagent_info") is not None:
                        raise ValueError("agy 审查不允许调用子代理")
                    tool = update.get("tool_name")
                    state = update.get("state")
                    if tool:
                        if tool in AGY_WRITE_TOOLS:
                            raise ValueError(f"agy 审查尝试调用写入工具 {tool}")
                        # ERROR/FAILED/CANCELLED 不能证明工具未执行（如命令已运行但退出码非零），
                        # 只放行进行中的状态、明确 DENIED，以及 agy 权限检查器在执行前匹配 deny 规则拦截的 ERROR；
                        # 进行中若最终完成，后续事件仍会触发失败。
                        if (tool not in AGY_READONLY_TOOLS
                                and state not in ("ACTIVE", "RUNNING", "DENIED")
                                and not _is_agy_deny_error(update)):
                            raise ValueError(f"agy 审查调用了非只读工具 {tool} ({state})")
            elif item.get("event") == "result":
                if result is not None:
                    raise ValueError("agy 单次执行出现多个结果")
                result = item.get("result")
    if not isinstance(result, dict) or result.get("status") != "SUCCESS":
        error = result.get("error") if isinstance(result, dict) else "未返回结果"
        raise ValueError(f"agy 执行失败 {error}")
    if result.get("denied_actions"):
        raise ValueError(f"agy 存在被拒绝的动作 {result['denied_actions']}")
    if not isinstance(result.get("response"), str):
        raise ValueError("agy 缺少最终消息")
    with output.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(result["response"])
    return model


class SubprocessRunner:
    def __init__(self, config):
        self.config = config

    def command(self, step, model, output_file, extra_args=()):
        cfg = self.config
        executable = shutil.which(cfg["cmd"][0])
        if not executable or not os.path.isabs(executable):
            raise FileNotFoundError(f"找不到有效的可执行文件 {cfg['cmd'][0]}")
        check_model(model)
        argv = [executable]
        for item in cfg["cmd"][1:]:
            if item == "{model_args}":
                if model:
                    argv.extend(arg.replace("{model}", model) for arg in cfg["model_args"])
            elif item == "{step_args}":
                argv.extend(cfg["step_args"][step.lower()])
            else:
                argv.append(item.replace("{final_file}", str(output_file)))
        argv.extend(extra_args)
        if executable.lower().endswith((".cmd", ".bat")):
            if any(re.search(r'[%!&|<>^"\r\n]', arg) for arg in argv):
                raise ValueError("批处理命令包含不安全的参数，请使用原生可执行文件")
        return argv

    def run(self, prompt, workdir, output_file, model, timeout_sec, step):
        start = time.monotonic()
        if output_file.exists():
            raise FileExistsError(output_file)
        # 发送前按最终协议字节串计量，直接写入 stdin，避免重复封装导致字节超限或协议失真。
        payload = encode_prompt(prompt, self.config)
        limit = prompt_limit(self.config)
        size = len(payload)
        if limit is not None and size > limit:
            return RunResult("FAILED", None, output_file, time.monotonic() - start,
                             f"提示词 {size} 字节超过上限 {limit} 字节")
        protocol = self.config.get("protocol")
        separate = protocol == "agy" or self.config["output_mode"] == "final_file"
        stdout = output_file.with_suffix(".stdout.log") if separate else output_file
        diagnostics = output_file.with_suffix(".stderr.log")
        # Windows 下向未读管道写长提示会阻塞超时计时。用临时文件作为标准输入。
        with contextlib.ExitStack() as stack:
            extra = []
            if protocol == "agy" and step == "REVIEW":
                settings_dir = Path(stack.enter_context(tempfile.TemporaryDirectory(
                    prefix="wb-agy-review-", ignore_cleanup_errors=True)))
                settings_path = settings_dir / "settings.json"
                settings_path.write_text(json.dumps(AGY_REVIEW_SETTINGS, ensure_ascii=False), encoding="utf-8")
                extra = ["--settings", str(settings_path)]
            source = stack.enter_context(tempfile.TemporaryFile())
            out = stack.enter_context(stdout.open("xb"))
            err = stack.enter_context(diagnostics.open("xb"))
            source.write(payload)
            source.seek(0)
            try:
                argv = self.command(step, model, output_file, extra)
                proc = subprocess.Popen(argv, cwd=workdir, env=child_env(), stdin=source,
                                        stdout=out, stderr=err, start_new_session=os.name != "nt")
            except (OSError, ValueError) as exc:
                return RunResult("FAILED", None, output_file, time.monotonic() - start, str(exc))
            try:
                proc.wait(timeout=timeout_sec)
            except subprocess.TimeoutExpired:
                stop_tree(proc, err)
                return RunResult("FAILED", proc.returncode, output_file, time.monotonic() - start,
                                 f"timeout {timeout_sec}s")
        error = None
        if proc.returncode:
            error = f"exit={proc.returncode}\n{tail(diagnostics)}\n{tail(stdout)}"
        actual = codex_model(diagnostics) if protocol == "codex" else None
        if not error and protocol == "agy":
            try:
                actual = agy_result(stdout, output_file, step)
            except ValueError as exc:
                error = str(exc)
        return RunResult("FAILED" if error else "OK", proc.returncode, output_file,
                         time.monotonic() - start, error, actual)


class ManualRunner:
    def run(self, prompt, workdir, output_file, model, timeout_sec, step):
        key = output_file.stem.split("_", 1)[0]
        packet = output_file.with_name(f"{key}_manual_packet.md")
        rid = packet.parent.parent.name
        if step == "REVIEW":
            instruction = (f"只读审查。将包含末尾裁决的完整答复以 UTF-8 保存到 {output_file} 。"
                           "如果客户端不能写该目录，请使用者复制回执。")
        else:
            instruction = "仅在上述工作区实施。不要改动工作台目录，不需要另写交接文件。"
        with packet.open("x", encoding="utf-8", newline="\n") as f:
            f.write(f"# {rid} · {packet.parent.name} · {step}\n\n工作区 {workdir}\n\n"
                    f"请在新会话中使用 {model or '客户端当前模型'}。\n\n{instruction}\n\n"
                    f"完成并停止操作后由使用者在终端执行 `wb run {rid}`。Agent 不得自行续跑。\n\n"
                    f"---\n\n{prompt}")
        return RunResult("WAITING_MANUAL", None, output_file, 0, packet=packet)


def make_runner(name, config):
    if config["type"] == "subprocess":
        return SubprocessRunner(config)
    if config["type"] == "manual":
        return ManualRunner()
    raise ValueError(f"不支持的 Runner {name}")
