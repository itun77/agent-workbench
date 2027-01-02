import errno
import hashlib
import os
import json
import re
import shutil
import stat
import subprocess
from copy import copy
from pathlib import Path, PurePosixPath

from .config import checked_path, is_link, is_sensitive_file, matches
from .models import Baseline, Blocked, Reason

# 仅对常见结构化数据/结果文件在审查超限时自动折叠，源码与文档保持完整交付。
AUTO_FOLD_SUFFIXES = frozenset({".json", ".jsonl", ".ndjson", ".csv", ".tsv"})
# 单文件差异不低于 32 KiB 才纳入自动折叠，避免小型配置与记录文件被连带折叠。
AUTO_FOLD_MIN_BYTES = 32 * 1024


def child_env():
    # 调用方可能由另一个仓库的 Git 工具启动，继承的路径会覆盖 -C。
    local = {"GIT_INDEX_FILE", "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR",
             "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_PREFIX"}
    return {k: v for k, v in os.environ.items() if k not in local}


def _paths(raw: bytes):
    return [os.fsdecode(name) for name in raw.split(b"\0") if name]


def _prefix_conflicts(paths):
    """识别变更路径集合中发生文件与同名目录互换的路径，避免 Git pathspec 前缀匹配串入邻近条目。"""
    path_set = set(paths)
    conflicts = set()
    for path in path_set:
        parts = path.split("/")
        for i in range(1, len(parts)):
            prefix = "/".join(parts[:i])
            if prefix in path_set:
                conflicts.add(path)
                conflicts.add(prefix)
    return conflicts


# 索引文件超过该大小时跳过进程内字节摘要缓存，直接交由 Git 读取。
_INDEX_CACHE_MAX_BYTES = 16 * 1024 * 1024
_VERIFIED_GIT_PATHS: set[str] = set()


def _windows_git_binary(wrapper: Path) -> Path:
    # 仅识别 Git for Windows 的标准安装布局，不改 PATH 或覆盖其他 Git 入口。
    if (not wrapper.is_absolute() or wrapper.name.lower() != "git.exe"
            or wrapper.parent.name.lower() != "cmd"):
        return wrapper
    root = wrapper.parent.parent
    binary = root / "mingw64" / "bin" / "git.exe"
    if (root / "git-cmd.exe").is_file() and binary.is_file():
        return binary
    return wrapper


def _git_executable() -> str:
    # which 在 Windows 上也可能匹配批处理脚本。仅标准安装走直连，其余保留原命令查找方式。
    if os.name == "nt" and (path := shutil.which("git")):
        wrapper = Path(path)
        binary = _windows_git_binary(wrapper)
        if binary != wrapper:
            return str(binary)
    return "git"


def _file_digest(path: Path) -> str | None:
    try:
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > _INDEX_CACHE_MAX_BYTES:
            return None
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


class Repository:
    def __init__(self, workspace: Path):
        self.root = workspace.resolve(strict=True)
        self._object_dir = None
        self._git_bin = _git_executable()
        # Windows 回退时 which 的结果未必是实际执行的文件，不能用它缓存版本。
        git_bin = self._git_bin
        if git_bin == "git":
            git_bin = None if os.name == "nt" else shutil.which("git")
        if git_bin is None or git_bin not in _VERIFIED_GIT_PATHS:
            version = self.git("--version")
            pair = re.search(rb"git version (\d+)\.(\d+)", version)
            if not pair or tuple(map(int, pair.groups())) < (2, 25):
                raise ValueError("要求 Git 2.25 或更高版本")
            if git_bin is not None:
                _VERIFIED_GIT_PATHS.add(git_bin)
        info = self.git("rev-parse", "--show-toplevel", "--git-common-dir",
                        "--git-path", "index", "--absolute-git-dir", "HEAD^{commit}")
        lines = info.splitlines()
        if len(lines) != 5:
            raise ValueError("无法解析仓库路径信息")
        toplevel, self.common_dir, self.index, git_dir = (
            (self.root / os.fsdecode(item)).resolve() for item in lines[:4]
        )
        if toplevel != self.root:
            raise ValueError("工作区必须是仓库顶层")
        if any((git_dir / name).exists() for name in ("MERGE_HEAD", "rebase-apply", "rebase-merge")):
            raise ValueError("仓库正在合并或变基")
        if (self.root / ".gitmodules").exists():
            raise ValueError("不支持子模块")
        self._index_cache: tuple[str, str] | None = None

    def git(self, *args, index=None, data=None, allow_detached=False):
        env = child_env()
        if self._object_dir is not None:
            env["GIT_OBJECT_DIRECTORY"] = str(self._object_dir)
            # Git 支持带引号的备用对象目录，路径中的列表分隔符也按字面处理。
            env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = json.dumps(
                (self.common_dir / "objects").as_posix(), ensure_ascii=False)
        if index is not None:
            env["GIT_INDEX_FILE"] = str(index.absolute())
        cmd = [self._git_bin, "--no-optional-locks", "--literal-pathspecs", "-C", str(self.root),
               "-c", "core.quotepath=false", *args]
        proc = subprocess.run(cmd, env=env, input=data, capture_output=True)
        if allow_detached and proc.returncode == 1:
            return b""
        proc.check_returncode()
        return proc.stdout

    def baseline(self):
        lines = self.git("rev-parse", "HEAD", "--symbolic-full-name", "HEAD").splitlines()
        if len(lines) != 2:
            raise ValueError("无法解析 HEAD 与分支信息")
        head = lines[0].strip().decode("ascii")
        raw_branch = os.fsdecode(lines[1].strip())
        branch = None if raw_branch in ("", "HEAD") else raw_branch
        # 仅当真实索引文件字节完全未变时复用上次 git ls-files 结果，避免重复启动子进程。
        before_digest = _file_digest(self.index)
        if before_digest is not None and self._index_cache is not None and before_digest == self._index_cache[0]:
            staged_fingerprint = self._index_cache[1]
        else:
            staged = self.git("ls-files", "-s", "-z")
            if any(item.startswith(b"160000 ") for item in staged.split(b"\0")):
                self._index_cache = None
                raise ValueError("真实索引中存在不支持的 gitlink")
            staged_fingerprint = hashlib.sha256(staged).hexdigest()
            after_digest = _file_digest(self.index)
            if before_digest is not None and before_digest == after_digest:
                self._index_cache = (before_digest, staged_fingerprint)
            else:
                self._index_cache = None
        return Baseline(head, branch, staged_fingerprint)

    def check(self, baseline: Baseline):
        current = self.baseline()
        if (current.head, current.branch) != (baseline.head, baseline.branch):
            raise Blocked(Reason.HEAD, "HEAD 或当前分支已变化")
        if current.index_fingerprint != baseline.index_fingerprint:
            raise Blocked(Reason.INDEX, "暂存内容已变化")

    def check_tracked_names(self, index=None):
        # status 和 ls-files --modified 都可能读取已跟踪文件的内容。
        for name in _paths(self.git("ls-files", "--cached", "-z", index=index)):
            if is_sensitive_file(name):
                raise ValueError(f"索引中不允许敏感文件 {name}")

    def check_clean(self, design_doc=None):
        self.check_tracked_names()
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
    def __init__(self, repo: Repository, run: Path, max_mb: int, *, preflight_private=None):
        self._private = preflight_private
        temporary = preflight_private is not None
        run = run.resolve(strict=True)
        if ((not temporary and not re.fullmatch(r"[0-9]{8}-[0-9]{3,}", run.name))
                or run.is_relative_to(repo.root) or repo.root.is_relative_to(run)):
            raise ValueError("运行目录无效")
        # 预审新增对象仅供本次快照、检出及复核使用，不改变原仓库或其他调用者。
        self.repo = copy(repo) if temporary else repo
        if temporary:
            self.repo._object_dir = run / "objects"
            self.repo._object_dir.mkdir()
        self.prefix = None if temporary else f"refs/wb/{run.name}/"
        self.limit = max_mb * 1024 * 1024
        self.last_backup_seq = None
        self._snapshot_cache: tuple[str, str] | None = None
        self._changes_cache: dict[tuple[str, str], dict[str, str]] = {}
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
        if self.prefix is None:
            # --modified 可能读取已跟踪文件，先只列索引中的路径。
            for name in _paths(self._git("ls-files", "--cached", "-z")):
                if self._private(name) and (self.repo.root / name).is_file():
                    raise ValueError("审查副本不允许敏感文件")
        elif self._snapshot_cache is None or _file_digest(self.index) != self._snapshot_cache[0]:
            self.repo.check_tracked_names(self.index)
        raw = self._git("ls-files", "--others", "--modified", "--exclude-standard", "-z")
        large = []
        for name in set(_paths(raw)):
            if self._private is None:
                if is_sensitive_file(name):
                    raise ValueError(f"快照不允许敏感文件 {name}")
            elif self._private(name) and (self.repo.root / name).is_file():
                raise ValueError("审查副本不允许敏感文件")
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
        return raw

    def pin(self, label, tree):
        if self.prefix is None:
            raise ValueError("临时审查快照不能写入运行引用")
        if not re.fullmatch(r"start|tested|[TR][1-9][0-9]*_(?:done|rejected)|backup_[1-9][0-9]*", label):
            raise ValueError("快照标签不合法")
        self._git("update-ref", self.prefix + label, _tree(tree))

    def tree_exists(self, tree):
        try:
            return self._git("cat-file", "-t", _tree(tree)).strip() == b"tree"
        except (ValueError, subprocess.CalledProcessError):
            return False

    def path_exists_in_tree(self, tree: str, path: str) -> bool:
        """检查路径在指定 Git tree 中是否已存在（含大小写冲突路径或同名父级文件）。"""
        _tree(tree)
        if self._git("ls-tree", "-z", tree, "--", path):
            return True
        target = path.casefold()
        target_prefix = target + "/"
        for row in _paths(self._git("ls-tree", "-r", "-z", tree)):
            found = row.split("\t", 1)[1].casefold()
            if found == target or found.startswith(target_prefix) or target.startswith(found + "/"):
                return True
        return False

    def read_blob(self, tree: str, path: str, *, max_bytes: int) -> bytes:
        """从指定 Git tree 按字面路径读取普通文件 blob，先校验类型与大小上限。"""
        _tree(tree)
        entries = _paths(self._git("ls-tree", "-l", "-z", tree, "--", path))
        if not entries:
            raise ValueError(f"最终快照缺少声明的结果文件 {path}")
        if len(entries) != 1:
            raise ValueError(f"结果路径匹配到多个条目 {path}")
        header, found_path = entries[0].split("\t", 1)
        if found_path != path:
            raise ValueError(f"结果路径不匹配 {path}")
        parts = header.split()
        if len(parts) != 4:
            raise ValueError(f"无法解析快照条目 {path}")
        mode, kind, oid, size_text = parts
        if kind != "blob" or mode not in ("100644", "100755"):
            raise ValueError(f"结果路径必须是普通文件 {path}")
        try:
            size = int(size_text)
        except ValueError as exc:
            raise ValueError(f"结果文件大小无效 {path}") from exc
        if size < 0 or size > max_bytes:
            raise ValueError(f"结果文件超过大小上限 {size}/{max_bytes} 字节")
        data = self._git("cat-file", "blob", oid)
        if len(data) != size or len(data) > max_bytes:
            raise ValueError(f"结果文件大小与快照不一致 {path}")
        return data

    def snapshot(self, label=None):
        dirty = self._check_sizes()
        if not dirty and self._snapshot_cache is not None:
            digest = _file_digest(self.index)
            if digest is not None and digest == self._snapshot_cache[0]:
                tree = self._snapshot_cache[1]
                if label is not None:
                    self.pin(label, tree)
                return tree
        if dirty and self.prefix is not None:
            # git add 的路径可匹配整个目录。逐文件更新临时索引，避免收集检查后出现的子项。
            files, directories = bytearray(), bytearray()
            for name in _paths(dirty):
                if name.endswith("/"):
                    raise ValueError("临时索引中存在不支持的 gitlink")
                paths = directories if (self.repo.root / name).is_dir() else files
                paths.extend(os.fsencode(name) + b"\0")
            if directories:
                # 文件已被同名目录替换，旧文件只从临时索引移除。
                self._git("update-index", "--force-remove", "-z", "--stdin", data=bytes(directories))
            if files:
                self._git("update-index", "--add", "--remove", "--replace", "-z", "--stdin", data=bytes(files))
        elif dirty:
            # 限定候选路径。文件可能在检查后变成同名目录，导出前仍需复查实际条目。
            self._git("add", "-A", "--pathspec-from-file=-", "--pathspec-file-nul", data=dirty)
        entries = self._git("ls-files", "-s", "-z").split(b"\0")
        if any(item.startswith(b"160000 ") for item in entries):
            self._snapshot_cache = None
            raise ValueError("临时索引中存在不支持的 gitlink")
        tree = self._git("write-tree").strip().decode("ascii")
        digest = _file_digest(self.index)
        self._snapshot_cache = (digest, tree) if digest is not None else None
        if label is not None:
            self.pin(label, tree)
        return tree

    def backup(self, tree):
        if self.prefix is None:
            raise ValueError("临时审查快照不能创建运行备份")
        prefix = self.prefix + "backup_"
        refs = self._git("for-each-ref", "--format=%(refname)", prefix + "*").decode("ascii")
        seq = max((int(ref.removeprefix(prefix)) for ref in refs.splitlines()), default=0) + 1
        # 空的旧值要求目标 ref 尚不存在，防止重试覆盖首份备份。
        self._git("update-ref", prefix + str(seq), _tree(tree), "")
        self.last_backup_seq = seq
        return seq

    def changes(self, before, after):
        key = (_tree(before), _tree(after))
        cached = self._changes_cache.get(key)
        if cached is not None:
            return dict(cached)
        fields = _paths(self._git("diff", "--no-renames", "--name-status", "-z", *key))
        result = dict(zip(fields[1::2], fields[::2], strict=True))
        self._changes_cache[key] = result
        return dict(result)

    def outside(self, before, after, allowed, generated, extra):
        patterns = (*allowed, *generated)
        return [p for p in self.changes(before, after)
                if p not in extra and not any(matches(rule, p) for rule in patterns)]

    def _core_patch(self, before, after, core, changes, *, code_only=False):
        # 字面路径也会匹配另一棵树中的同名目录。此时父文件和子文件必为反向增删。
        parents = {str(parent) for p in changes for parent in PurePosixPath(p).parents}
        ordinary = [p for p in core if p not in parents]
        args = ("diff", "--no-ext-diff", "--no-textconv")
        parts = []
        if ordinary:
            patch = self._git(*args, "--find-renames", before, after, "--", *ordinary)
            if code_only:
                # 在同一组路径上配对后再过滤，避免跨后缀改名被重新识别为整文件增删。
                groups = self._change_groups(before, after, ordinary)
                sections = re.split(rb"(?m)(?=^diff --git )", patch)[1:]
                if b"".join(sections) != patch:
                    raise ValueError("无法识别差异边界")
                patch = b"".join(section for group, section in zip(groups, sections, strict=True)
                                 if all(Path(p).suffix.casefold() not in AUTO_FOLD_SUFFIXES for p in group))
            parts.append(patch)
        for path in core:
            if path in parents and not (code_only and Path(path).suffix.casefold() in AUTO_FOLD_SUFFIXES):
                parts.append(self._git(*args, "--no-renames", "--diff-filter=" + changes[path],
                                       before, after, "--", path))
        return b"".join(parts)

    def _patch_paths(self, before, after, generated):
        core, auto = [], []
        changes = self.changes(before, after)
        for path in changes:
            group = auto if any(matches(pattern, path) for pattern in generated) else core
            group.append(path)
        return changes, core, auto

    def patch_sizes(self, before, after, generated):
        changes, core, _ = self._patch_paths(before, after, generated)
        total = len(self._core_patch(before, after, core, changes))
        data_files = sum(Path(p).suffix.casefold() in AUTO_FOLD_SUFFIXES for p in core)
        if 0 < data_files < len(core):
            code = len(self._core_patch(before, after, core, changes, code_only=True))
        else:
            code = 0 if data_files else total
        return dict(cumulative_diff_bytes=total, code_diff_bytes=code, data_diff_bytes=total - code)

    def patch(self, before, after, generated):
        changes, core, auto = self._patch_paths(before, after, generated)
        # 空 pathspec 会把 diff 扩大到整棵树；禁用外部 diff/textconv 避免钩子干扰。
        body = self._core_patch(before, after, core, changes)
        stats = (self._git("diff", "--no-ext-diff", "--no-textconv", "--stat",
                           before, after, "--", *auto) if auto else b"")
        return body, stats

    def _renamed_paths(self, before, after, core):
        """按与 patch() 一致的 core 集合识别重命名涉及的源路径与目标路径，避免折叠拆分重命名。"""
        return {p for group in self._change_groups(before, after, core) if len(group) == 2 for p in group}

    def _change_groups(self, before, after, core):
        if not core:
            return
        raw = self._git("diff", "--no-ext-diff", "--no-textconv", "--find-renames", "--name-status", "-z",
                        _tree(before), _tree(after), "--", *core)
        tokens = _paths(raw)
        i = 0
        while i < len(tokens):
            status = tokens[i]
            if status.startswith(("R", "C")):
                yield tokens[i + 1], tokens[i + 2]
                i += 3
            else:
                yield (tokens[i + 1],)
                i += 2

    def _blob_oid(self, tree, path):
        """校验指定快照中的条目是否为非可执行普通文件 blob（100644）并返回对象 ID；否则返回 None。"""
        raw = self._git("ls-tree", "-r", "-z", _tree(tree), "--", path)
        entries = [item for item in raw.split(b"\0") if item]
        if len(entries) != 1:
            return None
        meta, entry_path = entries[0].split(b"\t", 1)
        if os.fsdecode(entry_path) != path:
            return None
        mode, kind, oid = meta.decode("ascii").split(" ", 2)
        # 仅折叠 100644 普通数据文件，含可执行位或发生 100644<->100755 权限变化时必须保留完整差异。
        if kind != "blob" or mode != "100644":
            return None
        return oid

    def _read_blob(self, oid):
        content = self._git("cat-file", "blob", oid)
        return len(content), hashlib.sha256(content).hexdigest()

    def _review_segments(self, before, after, generated, folded):
        changes = self.changes(before, after)
        paths = [path for path in changes if path not in folded
                 and not any(matches(rule, path) for rule in generated)]
        if len(self._core_patch(before, after, paths, changes, code_only=True)) < AUTO_FOLD_MIN_BYTES:
            return None
        rows, parts = [], []
        line = 1
        for path in paths:
            status = changes[path]
            if status not in ("A", "D", "M"):
                return None
            # 拆开改名两端，状态过滤防止同名目录带出其他文件。
            part = self._git("diff", "--no-ext-diff", "--no-textconv", "--no-renames",
                             "--diff-filter=" + status, before, after, "--", path)
            try:
                part.decode("utf-8")
            except UnicodeDecodeError:
                return None
            if not part.endswith(b"\n") or b"\0" in part or b"\nBinary files " in part:
                return None
            for tree, absent in ((before, "A"), (after, "D")):
                if status != absent:
                    entry = self._git("ls-tree", "-z", tree, "--", path)
                    if not entry.startswith((b"100644 blob ", b"100755 blob ")):
                        return None
            end = line + part.count(b"\n")
            rows.append(f"{status} {json.dumps(path, ensure_ascii=False)} L{line}-{end - 1}")
            parts.append(part)
            line = end
        return rows, b"".join(parts)

    def fold_candidates(self, before, after, generated, min_bytes=AUTO_FOLD_MIN_BYTES):
        """筛出审查超限时允许自动折叠的大型结构化数据文件，按差异体积降序、路径升序稳定排列。"""
        before, after = _tree(before), _tree(after)
        changes = self.changes(before, after)
        conflicts = _prefix_conflicts(changes)
        core = [p for p in changes if not any(matches(pattern, p) for pattern in generated)]
        renamed = self._renamed_paths(before, after, core)
        if len(core) != len(changes):
            renamed |= self._renamed_paths(before, after, list(changes))
        candidates = []
        for path in core:
            status = changes[path]
            if status not in ("A", "M") or path in renamed or path in conflicts:
                continue
            if Path(path).suffix.casefold() not in AUTO_FOLD_SUFFIXES:
                continue
            diff_bytes = len(self._git("diff", "--no-ext-diff", "--no-textconv", before, after, "--", path))
            if diff_bytes < min_bytes:
                continue
            # 仅折叠普通文件的新增和修改，排除链接或类型异常条目；blob 内容延迟到确定折叠时再读取。
            after_oid = self._blob_oid(after, path)
            if after_oid is None:
                continue
            before_oid = self._blob_oid(before, path) if status == "M" else None
            if status == "M" and before_oid is None:
                continue
            candidates.append((path, status, diff_bytes, before_oid, after_oid))
        candidates.sort(key=lambda item: (-item[2], item[0]))
        return candidates

    def patch_with_folded(self, before, after, generated, folded):
        """将已选中的大体积数据文件移出正文 diff，保留其余文件完整差异并生成折叠摘要元数据。"""
        before, after = _tree(before), _tree(after)
        folded_paths = [item[0] for item in folded]
        folded_set = set(folded_paths)
        core, auto = [], []
        changes = self.changes(before, after)
        for path in changes:
            if path in folded_set:
                continue
            group = auto if any(matches(pattern, path) for pattern in generated) else core
            group.append(path)
        body = self._core_patch(before, after, core, changes)
        stats = self._git("diff", "--no-ext-diff", "--no-textconv", "--stat", before, after, "--", *auto) if auto else b""
        folded_stat = self._git("diff", "--no-ext-diff", "--no-textconv", "--stat", before, after, "--", *folded_paths) if folded_paths else b""
        meta = []
        for path, status, diff_bytes, before_oid, after_oid in folded:
            before_bytes, before_sha = self._read_blob(before_oid) if before_oid is not None else (None, None)
            after_bytes, after_sha = self._read_blob(after_oid)
            meta.append({
                "path": path,
                "status": status,
                "diff_bytes": diff_bytes,
                "before_bytes": before_bytes,
                "after_bytes": after_bytes,
                "before_sha256": before_sha,
                "after_sha256": after_sha,
                "base_tree": before,
                "tested_tree": after,
                "hash_source": "git_blob",
            })
        return body, stats, folded_stat, meta

    def _export_index(self, index, workspace, label):
        for row in _paths(self.repo.git("ls-files", "-s", "-z", index=index)):
            info, path = row.split("\t", 1)
            if self._private is not None:
                if self._private(path) or not info.startswith(("100644 ", "100755 ")):
                    raise ValueError("预审副本不允许链接或敏感文件")
                continue
            if not info.startswith(("100644 ", "100755 ")) or is_sensitive_file(path):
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

    def write_review_materials(self, workspace: Path, materials: dict[str, bytes]) -> str:
        """在临时审查副本内新建独占不冲突的资料子目录，写入固定文件名资料并与项目路径隔离。"""
        root = workspace.resolve(strict=True)
        if root == self.repo.root or self.repo.root.is_relative_to(root) or root.is_relative_to(self.repo.root):
            raise ValueError("资料目录只能写入独立临时审查副本")
        for name in materials:
            if not isinstance(name, str) or name in (".", "..") or not re.fullmatch(r"[A-Za-z0-9._-]+", name):
                raise ValueError(f"非法的审查资料文件名 {name!r}")
        base_name = ".wb_review_materials"
        mat_dir = None
        for index in range(1000):
            candidate_name = base_name if index == 0 else f"{base_name}_{index}"
            candidate = root / candidate_name
            if candidate.exists() or candidate.is_symlink():
                continue
            try:
                candidate.mkdir(exist_ok=False)
            except FileExistsError:
                continue
            mat_dir = candidate
            break
        if mat_dir is None:
            raise ValueError("无法在审查副本中创建独占资料子目录")
        for name, content in materials.items():
            with (mat_dir / name).open("xb") as stream:
                stream.write(content)
        return mat_dir.name

    def restore_files(self, target, paths):
        if paths:
            self._snapshot_cache = None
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
