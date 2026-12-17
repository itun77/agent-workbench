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
    if backend.get("protocol") == "agy" and role != "implement":
        raise ValueError("Antigravity 仅用于实施，审查需只读执行器")
    if model is None:
        model = (previous["model"] if name == previous["runner"]
                 else backend.get("default_model", ""))
    check_model(model)
    if backend["type"] == "subprocess" and model and not backend["model_args"]:
        raise ValueError(f"{name} 不支持指定模型")
    return {"runner": name, "model": model}


def verdict(text):
    lines = ANSI.sub("", text).replace("\r\n", "\n").rstrip().split("\n")
    if len(lines) >= 2:
        decision = re.fullmatch(r"VERDICT:[ \t]*(PASS|REJECT|BLOCKED)[ \t]*", lines[-2])
        summary = re.fullmatch(r"SUMMARY:[ \t]*(\S[^\r\n]*)", lines[-1])
        if decision and summary:
            return decision[1], summary[1]
    return None, None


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


def agy_result(stdout, output):
    model = result = None
    with stdout.open(encoding="utf-8") as stream:
        for line in stream:
            item = json.loads(line)
            if not isinstance(item, dict):
                raise ValueError("无效 agy 事件")
            if item.get("event") == "init":
                init = item.get("init")
                if isinstance(init, dict) and init.get("model"):
                    model = init["model"]
                    check_model(model)
            elif item.get("event") == "result":
                if result is not None:
                    raise ValueError("agy 单次执行出现多个结果")
                result = item.get("result")
    if not isinstance(result, dict) or result.get("status") != "SUCCESS":
        error = result.get("error") if isinstance(result, dict) else "未返回结果"
        raise ValueError(f"agy 执行失败 {error}")
    if not isinstance(result.get("response"), str):
        raise ValueError("agy 缺少最终消息")
    with output.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(result["response"])
    return model


class SubprocessRunner:
    def __init__(self, config):
        self.config = config

    def command(self, step, model, output_file):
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
        if executable.lower().endswith((".cmd", ".bat")):
            if any(re.search(r'[%!&|<>^"\r\n]', arg) for arg in argv):
                raise ValueError("批处理命令包含不安全的参数，请使用原生可执行文件")
        return argv

    def run(self, prompt, workdir, output_file, model, timeout_sec, step):
        start = time.monotonic()
        if output_file.exists():
            raise FileExistsError(output_file)
        protocol = self.config.get("protocol")
        if protocol == "agy":
            prompt = json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"
        separate = protocol == "agy" or self.config["output_mode"] == "final_file"
        stdout = output_file.with_suffix(".stdout.log") if separate else output_file
        diagnostics = output_file.with_suffix(".stderr.log")
        # Windows 下向未读管道写长提示会阻塞超时计时。用临时文件作为标准输入。
        with tempfile.TemporaryFile() as source, stdout.open("xb") as out, diagnostics.open("xb") as err:
            source.write(prompt.encode("utf-8"))
            source.seek(0)
            try:
                argv = self.command(step, model, output_file)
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
                actual = agy_result(stdout, output_file)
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
