import errno
import hashlib
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

from .config import checked_path, is_link, matches
from .models import Baseline, Blocked, Reason


def child_env():
    # 调用方可能由另一个仓库的 Git 工具启动，继承的路径会覆盖 -C。
    local = {"GIT_INDEX_FILE", "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR",
             "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_PREFIX"}
    return {k: v for k, v in os.environ.items() if k not in local}


def _paths(raw: bytes):
    return [os.fsdecode(name) for name in raw.split(b"\0") if name]


class Repository:
    def __init__(self, workspace: Path):
        self.root = workspace.resolve(strict=True)
        version = self.git("--version")
        pair = re.search(rb"git version (\d+)\.(\d+)", version)
        if not pair or tuple(map(int, pair.groups())) < (2, 25):
            raise ValueError("要求 Git 2.25 或更高版本")
        if self._path("--show-toplevel") != self.root:
            raise ValueError("工作区必须是仓库顶层")
        self.common_dir = self._path("--git-common-dir")
        self.index = self._path("--git-path", "index")
        git_dir = self._path("--absolute-git-dir")
        if any((git_dir / name).exists() for name in ("MERGE_HEAD", "rebase-apply", "rebase-merge")):
            raise ValueError("仓库正在合并或变基")
        if (self.root / ".gitmodules").exists():
            raise ValueError("不支持子模块")
        self.git("rev-parse", "--verify", "HEAD^{commit}")

    def git(self, *args, index=None, data=None, allow_detached=False):
        env = child_env()
        if index is not None:
            env["GIT_INDEX_FILE"] = str(index.absolute())
        cmd = ["git", "--no-optional-locks", "--literal-pathspecs", "-C", str(self.root),
               "-c", "core.quotepath=false", *args]
        proc = subprocess.run(cmd, env=env, input=data, capture_output=True)
        if allow_detached and proc.returncode == 1:
            return b""
        proc.check_returncode()
        return proc.stdout

    def _path(self, *args):
        value = os.fsdecode(self.git("rev-parse", *args).rstrip(b"\r\n"))
        return (self.root / value).resolve()

    def baseline(self):
        head = self.git("rev-parse", "HEAD").strip().decode("ascii")
        branch = self.git("symbolic-ref", "-q", "HEAD", allow_detached=True)
        staged = self.git("ls-files", "-s", "-z")
        if any(item.startswith(b"160000 ") for item in staged.split(b"\0")):
            raise ValueError("真实索引中存在不支持的 gitlink")
        return Baseline(head, os.fsdecode(branch.rstrip(b"\r\n")) or None,
                        hashlib.sha256(staged).hexdigest())

    def check(self, baseline: Baseline):
        current = self.baseline()
        if (current.head, current.branch) != (baseline.head, baseline.branch):
            raise Blocked(Reason.HEAD, "HEAD 或当前分支已变化")
        if current.index_fingerprint != baseline.index_fingerprint:
            raise Blocked(Reason.INDEX, "暂存内容已变化")

    def check_clean(self, design_doc=None):
        # 禁用重命名折叠，保证原路径和新路径分别接受检查。
        raw = self.git("status", "--porcelain=v1", "--untracked-files=all", "--no-renames", "-z")
        dirty = [item[3:] for item in _paths(raw) if item[3:] != design_doc]
        if dirty:
            raise ValueError(f"工作区包含未确认的修改 {dirty}")


def _tree(tree):
    if not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", tree):
        raise ValueError(f"需要完整的 tree 对象 ID {tree}")
    return tree


def tree_fingerprint(root: Path):
    """计算导出目录中全部条目（含目录、链接和文件内容）的摘要。"""
    digest = hashlib.sha256()
    for base, dirs, files in os.walk(root):
        dirs.sort()
        files.sort()
        base_path = Path(base)
        rel_dir = base_path.relative_to(root).as_posix()
        digest.update(f"D\0{rel_dir}\0".encode("utf-8", errors="surrogateescape"))
        for name in list(dirs):
            path = base_path / name
            if is_link(path.lstat()):
                dirs.remove(name)
                rel = path.relative_to(root).as_posix()
                digest.update(f"L\0{rel}\0{os.readlink(path)}\0".encode("utf-8", errors="surrogateescape"))
        for name in files:
            path = base_path / name
            rel = path.relative_to(root).as_posix()
            info = path.lstat()
            if is_link(info):
                digest.update(f"L\0{rel}\0{os.readlink(path)}\0".encode("utf-8", errors="surrogateescape"))
            else:
                digest.update(f"F\0{rel}\0{info.st_size}\0".encode("utf-8", errors="surrogateescape"))
                with path.open("rb") as stream:
                    while chunk := stream.read(65536):
                        digest.update(chunk)
    return digest.hexdigest()


class Snapshots:
    def __init__(self, repo: Repository, run: Path, max_mb: int):
        self.repo = repo
        run = run.resolve(strict=True)
        if (not re.fullmatch(r"[0-9]{8}-[0-9]{3,}", run.name)
                or run.is_relative_to(repo.root) or repo.root.is_relative_to(run)):
            raise ValueError("运行目录无效")
        self.prefix = f"refs/wb/{run.name}/"
        self.limit = max_mb * 1024 * 1024
        self.last_backup_seq = None
        self.index = checked_path(run, "tmp.index")
        if self.index.exists() and repo.index.exists() and self.index.samefile(repo.index):
            raise ValueError("临时索引与真实索引指向相同文件")
        if not self.index.exists():
            try:
                shutil.copyfile(repo.index, self.index)
            except OSError:
                # 只移除本次复制可能留下的不完整临时索引。
                self.index.unlink(missing_ok=True)
                self._git("read-tree", "HEAD")

    def _git(self, *args, data=None):
        return self.repo.git(*args, index=self.index, data=data)

    def _check_sizes(self):
        raw = self._git("ls-files", "--others", "--modified", "--exclude-standard", "-z")
        large = []
        for name in set(_paths(raw)):
            # 删除、以及父目录已被文件替换的条目都可能出现在 --modified 中。
            path = self.repo.root
            for part in name.rstrip("/").split("/"):
                path /= part
                try:
                    info = path.lstat()
                except (FileNotFoundError, NotADirectoryError):
                    break
                if is_link(info):
                    raise ValueError(f"拒绝通过链接拍摄快照 {path}")
            else:
                if stat.S_ISREG(info.st_mode) and info.st_size > self.limit:
                    large.append(name)
        if large:
            raise Blocked(Reason.LARGE, str(sorted(large)))

    def pin(self, label, tree):
        if not re.fullmatch(r"start|tested|[TR][1-9][0-9]*_(?:done|rejected)|backup_[1-9][0-9]*", label):
            raise ValueError("快照标签不合法")
        self._git("update-ref", self.prefix + label, _tree(tree))

    def tree_exists(self, tree):
        try:
            return self._git("cat-file", "-t", _tree(tree)).strip() == b"tree"
        except (ValueError, subprocess.CalledProcessError):
            return False

    def snapshot(self, label=None):
        self._check_sizes()
        self._git("add", "-A")
        entries = self._git("ls-files", "-s", "-z").split(b"\0")
        if any(item.startswith(b"160000 ") for item in entries):
            raise ValueError("临时索引中存在不支持的 gitlink")
        tree = self._git("write-tree").strip().decode("ascii")
        if label is not None:
            self.pin(label, tree)
        return tree

    def backup(self, tree):
        prefix = self.prefix + "backup_"
        refs = self._git("for-each-ref", "--format=%(refname)", prefix + "*").decode("ascii")
        seq = max((int(ref.removeprefix(prefix)) for ref in refs.splitlines()), default=0) + 1
        # 空的旧值要求目标 ref 尚不存在，防止重试覆盖首份备份。
        self._git("update-ref", prefix + str(seq), _tree(tree), "")
        self.last_backup_seq = seq
        return seq

    def changes(self, before, after):
        fields = _paths(self._git("diff", "--no-renames", "--name-status", "-z",
                                  _tree(before), _tree(after)))
        return dict(zip(fields[1::2], fields[::2], strict=True))

    def outside(self, before, after, allowed, generated, extra):
        patterns = (*allowed, *generated)
        return [p for p in self.changes(before, after)
                if p not in extra and not any(matches(rule, p) for rule in patterns)]

    def patch(self, before, after, generated):
        core, auto = [], []
        for path in self.changes(before, after):
            group = auto if any(matches(pattern, path) for pattern in generated) else core
            group.append(path)
        # 空 pathspec 会把 diff 扩大到整棵树。
        body = self._git("diff", "--find-renames", before, after, "--", *core) if core else b""
        stats = self._git("diff", "--stat", before, after, "--", *auto) if auto else b""
        return body, stats

    def _export_index(self, index, workspace, label):
        for row in _paths(self.repo.git("ls-files", "-s", "-z", index=index)):
            info, path = row.split("\t", 1)
            name = Path(path).name.casefold()
            if (not info.startswith(("100644 ", "100755 ")) or
                    (name.startswith(".env") and name != ".env.example") or
                    name.startswith("credentials") or name.endswith((".pem", ".key", ".p12", ".pfx"))):
                raise ValueError(f"{label}不允许链接或敏感文件 {path}")
        self.repo.git("checkout-index", "--all", "--prefix=" + workspace.as_posix() + "/", index=index)

    def regression_copy(self, start, candidate, tests, temp, remove=()):
        """在独立索引合成起点代码和新版测试，仅往临时目录写文件。"""
        index = temp / "control.index"
        workspace = temp / "control"
        workspace.mkdir()
        self.repo.git("read-tree", _tree(start), index=index)
        if remove:
            self.repo.git("rm", "--cached", "--ignore-unmatch", "--", *remove, index=index)
        if tests:
            self.repo.git("restore", "--staged", "--source=" + _tree(candidate), "--", *tests, index=index)
        tree = self.repo.git("write-tree", index=index).decode().strip()
        self._export_index(index, workspace, "对照副本")
        return workspace, tree

    def review_copy(self, target, temp):
        """导出无 .git 的临时审查副本，避免非硬只读执行器直接操作真实工作区。"""
        index = temp / "review.index"
        workspace = temp / "review"
        workspace.mkdir()
        self.repo.git("read-tree", _tree(target), index=index)
        self._export_index(index, workspace, "审查副本")
        return workspace

    def restore_files(self, target, paths):
        if paths:
            payload = b"".join(os.fsencode(p) + b"\0" for p in paths)
            self._git("restore", "--source=" + _tree(target), "--worktree",
                      "--pathspec-from-file=-", "--pathspec-file-nul", data=payload)

    def _preflight(self, target, current):
        restore, remove = [], []
        changes = self.changes(target, current)
        # 拒绝目标为链接的条目，即使当前位置不存在。
        if changes:
            entries = self._git("ls-tree", "-r", "-z", target)
            for entry in entries.split(b"\0"):
                if entry.startswith((b"120000 ", b"160000 ")):
                    name = os.fsdecode(entry.split(b"\t", 1)[1])
                    if name in changes:
                        raise ValueError(f"不支持的恢复目标 {name}")
        for name, kind in changes.items():
            path = checked_path(self.repo.root, name)
            if path.exists() and not path.is_file():
                raise ValueError(f"文件与目录冲突 {name}")
            if kind == "D" and path.exists():
                raise ValueError(f"当前文件未进入备份快照 {name}")
            if kind in ("M", "D", "T"):
                restore.append(name)
            elif kind == "A":
                remove.append(name)
            else:
                raise ValueError(f"未知的路径变化 {kind} {name}")
        return restore, remove

    def _remove_added(self, name):
        path = checked_path(self.repo.root, name)
        path.unlink()
        for parent in path.parents:
            if parent == self.repo.root:
                break
            try:
                parent.rmdir()
            except OSError as exc:
                if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                    raise
                break

    def rollback(self, target: str, baseline: Baseline):
        self.repo.check(baseline)
        if self._git("cat-file", "-t", _tree(target)).strip() != b"tree":
            raise ValueError("回滚必须指向 tree")
        try:
            current = self.snapshot()
            self.backup(current)
            restore, remove = self._preflight(target, current)
            self.restore_files(target, restore)
            for name in remove:
                self._remove_added(name)
            actual = self.snapshot()
            self.repo.check(baseline)
            if actual != target:
                raise ValueError(f"回滚结果不一致 {actual} != {target}")
        except (OSError, ValueError, Blocked, subprocess.CalledProcessError) as exc:
            raise Blocked(Reason.ROLLBACK, str(exc)) from exc
