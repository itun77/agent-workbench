import errno
import hashlib
import json
import os
import re
import time
from contextlib import ExitStack, contextmanager
from datetime import datetime
from pathlib import Path

from .config import checked_path, resolve_home

if os.name == "nt":
    import msvcrt
else:
    import fcntl


class Busy(RuntimeError):
    """占用权未知或属于其他运行时，不自动抢锁。"""


class _Contended(Busy):
    pass


@contextmanager
def file_lock(path: Path):
    # Windows 从当前偏移量开始加锁，所有进程必须锁同一个字节。
    with path.open("a+b", buffering=0) as stream:
        stream.seek(0)
        try:
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise _Contended(f"文件锁被占用 {path}") from exc
            raise
        try:
            yield
        finally:
            if os.name == "nt":
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def request_key_hash(project: str, request_id: str) -> str:
    """按项目名与外部请求编号生成稳定且区分大小写的哈希键，避免路径注入与大小写文件系统冲突。"""
    return hashlib.sha256(f"{project}\0{request_id}".encode("utf-8")).hexdigest()


@contextmanager
def request_lock(home: Path | None, project: str, request_id: str):
    """按 (project, request_id) 获取非阻塞文件锁，覆盖绑定检查到首次状态发布，不与 history_lock 嵌套。"""
    data_home = resolve_home(home)
    requests_dir = checked_path(data_home, "requests")
    if requests_dir.exists():
        if not requests_dir.is_dir():
            raise ValueError(f"请求目录不是目录 {requests_dir}")
    else:
        requests_dir.mkdir(parents=True, exist_ok=True)
    key_hash = request_key_hash(project, request_id)
    lock_path = checked_path(data_home, f"requests/{key_hash}.lock")
    if lock_path.exists() and not lock_path.is_file():
        raise ValueError(f"请求锁路径不是普通文件 {lock_path}")
    binding_path = checked_path(data_home, f"requests/{key_hash}.json")
    with file_lock(lock_path):
        yield binding_path


@contextmanager
def history_lock(home: Path | None = None):
    data_home = resolve_home(home)
    runs = data_home / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    # 不同项目可以同时完成，只有编号分配和历史刷盘需要短暂串行。
    with ExitStack() as stack:
        deadline = time.monotonic() + 5
        while True:
            try:
                stack.enter_context(file_lock(runs / "history.lock"))
                break
            except _Contended:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.025)
        yield data_home / "data/history.jsonl"


def allocate_run(home: Path | None = None, day: str | None = None) -> Path:
    day = day or datetime.now().strftime("%Y%m%d")
    if not re.fullmatch("[0-9]{8}", day):
        raise ValueError("无效的运行日期")
    data_home = resolve_home(home)
    runs = data_home / "runs"
    with history_lock(data_home) as history:
        ids = {p.name for p in runs.iterdir()}
        if history.exists():
            with history.open(encoding="utf-8") as f:
                ids.update(json.loads(line)["run_id"] for line in f)
    numbers = [int(s[9:]) for s in ids if re.fullmatch(day + r"-[0-9]{3,}", s)]
    index = max(numbers, default=0) + 1
    while True:
        folder = runs / f"{day}-{index:03d}"
        try:
            folder.mkdir()
        except FileExistsError:
            index += 1
        else:
            return folder


class RepoLock:
    """仓库占用权跨进程保留。申请和释放时由调用方持有本次运行的 run.lock。"""

    def __init__(self, common_dir: Path, run: Path, workspace: Path):
        self.path = common_dir / "wb.lock"
        self.run = run.resolve()
        self.engine = self.run.parent.parent
        self.identity = {"engine": str(self.engine), "run_id": self.run.name,
                         "workspace": str(workspace.resolve())}

    def owner(self):
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise Busy(f"占用锁不可读，须人工核实 {self.path}") from exc
        if (not isinstance(data, dict) or not all(isinstance(data.get(k), str) for k in self.identity)
                or not re.fullmatch(r"[0-9]{8}-[0-9]{3,}", data["run_id"])):
            raise Busy(f"占用锁格式异常，须人工核实 {self.path}")
        return data

    def acquire(self):
        try:
            stream = self.path.open("x", encoding="utf-8", newline="\n")
        except FileExistsError as exc:
            owner = self.owner()
            raise Busy(f"仓库已由 {owner['engine']} {owner['run_id']} 占用") from exc
        try:
            with stream:
                json.dump(dict(self.identity, created_at=datetime.now().astimezone().isoformat()),
                          stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
        except OSError:
            self.path.unlink()
            raise

    def check_owner(self):
        owner = self.owner()
        if any(owner[k] != value for k, value in self.identity.items()):
            raise Busy(f"占用锁不属于当前运行 {self.path}")

    def release(self):
        self.check_owner()
        self.path.unlink()

    def status(self) -> str:
        owner = self.owner()
        if owner["engine"] != str(self.engine):
            raise Busy(f"其他数据目录 {owner['engine']}")
        folder = self.engine / "runs" / owner["run_id"]
        state = folder / "state.json"
        if not folder.is_dir() or folder.resolve() != folder:
            raise Busy(f"运行目录不可用 {folder}")
        if state.exists():
            return json.loads(state.read_text(encoding="utf-8"))["status"]
        try:
            with file_lock(folder / "run.lock"):
                if self.owner() != owner:
                    raise RuntimeError("检查期间占用者已变化")
                if state.exists():
                    return json.loads(state.read_text(encoding="utf-8"))["status"]
                return "interrupted"
        except _Contended:
            return "initializing"
