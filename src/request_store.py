import json
import re
import stat
from pathlib import Path

from . import report
from .config import checked_path, is_link


REQUEST_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_RUN_ID_RE = re.compile(r"[0-9]{8}-[0-9]{3,}")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


class RequestConflict(ValueError):
    """同一项目与请求编号已绑定其他初始化参数。"""


class RequestUnavailable(ValueError):
    """请求绑定对应的记录或运行状态缺失、损坏或身份冲突，须人工核查。"""


def validate_request_id(request_id: str) -> str:
    if not isinstance(request_id, str) or not REQUEST_ID_RE.fullmatch(request_id):
        raise ValueError("请求编号格式无效")
    return request_id


class _FrozenInput:
    """基于单次读取字节串的内存视图，确保校验与请求绑定使用完全一致的任务单字节。"""

    def __init__(self, data: bytes):
        self._data = bytes(data)

    def read_bytes(self) -> bytes:
        return self._data

    def read_text(self, encoding: str = "utf-8", errors: str = "strict") -> str:
        return self._data.decode(encoding, errors)


def load_request_binding(home: Path, binding_path: Path, *, project: str, request_id: str,
                         tasks_sha256: str, allow_dirty: bool, workspace: str, plan,
                         read_state, is_link_fn=is_link):
    try:
        info = binding_path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise RequestUnavailable("请求绑定记录不可读，需人工核查") from exc
    if is_link_fn(info) or not stat.S_ISREG(info.st_mode):
        raise RequestUnavailable("请求绑定记录不是普通文件，需人工核查")
    try:
        data = json.loads(binding_path.read_bytes().decode("utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        raise RequestUnavailable("请求绑定记录损坏，需人工核查") from exc
    if (not isinstance(data, dict)
            or type(data.get("request_version")) is not int
            or data["request_version"] != 1
            or data.get("project") != project
            or data.get("request_id") != request_id
            or not isinstance(data.get("run_id"), str)
            or not _RUN_ID_RE.fullmatch(data["run_id"])
            or not isinstance(data.get("tasks_sha256"), str)
            or not _SHA256_RE.fullmatch(data["tasks_sha256"])
            or type(data.get("allow_dirty")) is not bool
            or not isinstance(data.get("workspace"), str)
            or not data["workspace"]
            or not isinstance(data.get("created_at"), str)
            or not data["created_at"]):
        raise RequestUnavailable("请求绑定记录字段无效或身份冲突，需人工核查")
    if (data["tasks_sha256"] != tasks_sha256
            or data["allow_dirty"] != allow_dirty
            or data["workspace"] != workspace):
        raise RequestConflict("请求编号已绑定其他初始化参数")
    rid = data["run_id"]
    try:
        folder = checked_path(home, f"runs/{rid}")
        state = read_state(home, rid)
        if (state.get("project") != project
                or state.get("tasks_sha256") != tasks_sha256
                or type(state.get("allow_dirty")) is not bool
                or state["allow_dirty"] != allow_dirty
                or state.get("workspace") != workspace
                or state.get("request_id") != request_id):
            raise RequestUnavailable("请求绑定与运行状态身份冲突，需人工核查")
        report.run_snapshot(state, original_task_ids=[t.id for t in plan.tasks])
        report.validate_delivery(state, expected_result_file=plan.result_file)
    except RequestUnavailable:
        raise
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError, RecursionError) as exc:
        raise RequestUnavailable("请求绑定对应的运行状态缺失或损坏，需人工核查") from exc
    return folder, state


def publish_request_binding(binding_path: Path, *, project: str, request_id: str,
                            run_id: str, tasks_sha256: str, allow_dirty: bool, workspace: str,
                            created_at: str):
    try:
        binding_path.lstat()
    except FileNotFoundError:
        pass
    else:
        raise RequestUnavailable("请求绑定已存在，拒绝覆盖，需人工核查")
    record = {
        "request_version": 1,
        "project": project,
        "request_id": request_id,
        "run_id": run_id,
        "tasks_sha256": tasks_sha256,
        "allow_dirty": allow_dirty,
        "workspace": workspace,
        "created_at": created_at,
    }
    report.atomic_write(binding_path, json.dumps(record, ensure_ascii=False, indent=2) + "\n")
