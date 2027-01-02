import atexit
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.git_ops import AUTO_FOLD_MIN_BYTES, Repository, Snapshots, child_env
from src.models import Blocked

_TEMPLATE_DIR: tempfile.TemporaryDirectory | None = None
_TEMPLATE_REPO: Path | None = None


def _template_repo() -> Path:
    """每个测试进程仅初始化一次空白合成仓库，各用例通过 copytree 获得独立副本。"""
    global _TEMPLATE_DIR, _TEMPLATE_REPO
    if _TEMPLATE_REPO is None or not _TEMPLATE_REPO.exists():
        _TEMPLATE_DIR = tempfile.TemporaryDirectory(prefix="wb-git-fixture-", ignore_cleanup_errors=True)
        atexit.register(_TEMPLATE_DIR.cleanup)
        root = Path(_TEMPLATE_DIR.name) / "repo"
        root.mkdir()
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        for args in (
            ("init", "-q"),
            ("config", "user.name", "WB test"),
            ("config", "user.email", "test@example.invalid"),
            ("config", "core.autocrlf", "false"),
        ):
            subprocess.check_output(["git", "-C", str(root), *args], env=env)
        (root / ".gitignore").write_bytes(b"*.local\n")
        (root / "a.txt").write_bytes(b"base\n")
        (root / "中文.txt").write_bytes("initial\n".encode())
        subprocess.check_output(["git", "-C", str(root), "add", "-A"], env=env)
        subprocess.check_output(["git", "-C", str(root), "commit", "-qm", "synthetic fixture"], env=env)
        _TEMPLATE_REPO = root
    return _TEMPLATE_REPO


class GitExecutableTests(unittest.TestCase):
    def test_git_command_keeps_default_lookup_for_nonstandard_paths(self):
        from src.git_ops import _git_executable

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for platform, path in (
                ("nt", None), ("nt", root / "git.cmd"), ("nt", root / "git.bat"),
                ("nt", root / "tools" / "git.exe"), ("nt", Path("cmd") / "git.exe"),
                ("posix", root / "bin" / "git"),
            ):
                with (
                    self.subTest(platform=platform, path=path),
                    patch("src.git_ops.os") as system,
                    patch("src.git_ops.shutil.which", return_value=str(path) if path else None),
                ):
                    system.name = platform
                    self.assertEqual(_git_executable(), "git")

    def test_windows_git_installation_and_fallbacks(self):
        from src.git_ops import _git_executable, _windows_git_binary

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "Git demo"
            wrapper = root / "cmd" / "git.exe"
            wrapper.parent.mkdir(parents=True)
            wrapper.touch()
            binary = root / "mingw64" / "bin" / "git.exe"
            binary.parent.mkdir(parents=True)
            binary.touch()
            # 自定义包装器旁边即使有同名文件，也不能仅凭相对位置切换。
            self.assertEqual(_windows_git_binary(wrapper), wrapper)
            (root / "git-cmd.exe").touch()
            self.assertEqual(_windows_git_binary(wrapper), binary)
            with patch("src.git_ops.os") as system, patch("src.git_ops.shutil.which", return_value=str(wrapper)):
                system.name = "nt"
                self.assertEqual(_git_executable(), str(binary))
                system.name = "posix"
                self.assertEqual(_git_executable(), "git")
            self.assertEqual(_windows_git_binary(binary), binary)
            shim = root / "tools" / "git.exe"
            self.assertEqual(_windows_git_binary(shim), shim)
            binary.unlink()
            self.assertEqual(_windows_git_binary(wrapper), wrapper)


class GitFixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "临时 project"
        self.run = self.base / "runs" / "20260101-001"
        self.run.mkdir(parents=True)
        clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        clean.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        env = patch.dict(os.environ, clean, clear=True)
        env.start()
        self.addCleanup(env.stop)
        shutil.copytree(_template_repo(), self.root)

    def put(self, name, value):
        p = self.root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(value.encode())
        return p

    def git(self, *args):
        return subprocess.check_output(["git", "-C", self.root, *args]).strip()

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-qm", "synthetic fixture")

    def snapshots(self, limit=1):
        self.repo = Repository(self.root)
        self.baseline = self.repo.baseline()
        self.snap = Snapshots(self.repo, self.run, max_mb=limit)
        return self.snap.snapshot("start")


class GitCommandTests(GitFixture):
    def test_batch_path_is_not_used_for_git_commands(self):
        from src.engine import engine_version

        head = self.git("rev-parse", "HEAD").decode("ascii")
        for suffix in ("cmd", "bat"):
            script = self.base / f"git.{suffix}"
            with self.subTest(suffix=suffix), patch("src.git_ops.shutil.which", return_value=str(script)):
                self.assertEqual(engine_version(self.root), (head, False))
                self.assertEqual(Repository(self.root).baseline().head, head)

    def test_engine_and_snapshots_match_git(self):
        from src.engine import engine_version

        head = self.git("rev-parse", "HEAD").decode("ascii")
        self.assertEqual(engine_version(self.root), (head, False))
        self.put("new file.txt", "new\n")
        self.assertEqual(engine_version(self.root), (head, True))
        self.git("add", "new file.txt")
        self.assertEqual(engine_version(self.root), (head, True))
        staged = self.git("write-tree").decode("ascii")
        self.assertEqual(self.snapshots(), staged)
        self.put("a.txt", "changed\n")
        self.assertNotEqual(self.snap.snapshot(), staged)
        self.assertEqual(self.git("write-tree").decode("ascii"), staged)


class SnapshotTests(GitFixture):
    def test_tracked_sensitive_name_stops_before_content_checks(self):
        oid = self.git("rev-parse", "HEAD:a.txt").decode()
        self.git("update-index", "--add", "--cacheinfo", f"100644,{oid},demo.KEY")
        (self.root / "demo.KEY").touch()
        repo = Repository(self.root)
        snap = Snapshots(repo, self.run, max_mb=1)
        for check in (repo.check_clean, snap.snapshot):
            with self.subTest(check=check.__name__), patch.object(repo, "git", wraps=repo.git) as git:
                with self.assertRaisesRegex(ValueError, "敏感"):
                    check()
                for call in git.call_args_list:
                    self.assertNotIn(call.args[0], ("status", "add", "update-index"))
                    self.assertNotIn("--modified", call.args)

    def test_snapshot_rejects_new_sensitive_name_before_storing_objects(self):
        (self.root / "credentials.local").touch()  # 使用夹具中已有的忽略规则
        self.put(".env.example", "example")
        start = self.snapshots()
        self.assertTrue(self.snap.path_exists_in_tree(start, ".env.example"))
        self.assertFalse(self.snap.path_exists_in_tree(start, "credentials.local"))
        before = self.git("count-objects", "-v")
        (self.root / "credentials-demo.txt").touch()
        with self.assertRaisesRegex(ValueError, "敏感"):
            self.snap.snapshot()
        self.assertEqual(self.git("count-objects", "-v"), before)

    def test_snapshot_only_collects_checked_paths(self):
        start = self.snapshots()
        self.put("a.txt", "changed")
        self.put("swap", "file")
        check = self.snap._check_sizes

        def after_check():
            paths = check()
            (self.root / "swap").rename(self.base / "previous")
            self.put("swap/late.txt", "unchecked child")
            self.put("late.txt", "unchecked sibling")
            return paths

        with patch.object(self.snap, "_check_sizes", after_check):
            tree = self.snap.snapshot()
        self.assertEqual(self.snap.changes(start, tree), {"a.txt": "M"})
        self.assertEqual(set(self.snap.changes(tree, self.snap.snapshot())), {"late.txt", "swap/late.txt"})

    def test_dirty_baseline_two_tasks_and_backup(self):
        self.put("a.txt", "staged\n")
        self.git("add", "a.txt")
        self.put("a.txt", "dirty\n")
        self.put("before.txt", "untracked")
        start = self.snapshots()
        self.assertEqual(self.git("cat-file", "-t", f"refs/wb/{self.run.name}/start"), b"tree")
        self.put("a.txt", "first\n")
        first = self.snap.snapshot("T1_done")
        (self.root / "中文.txt").rename(self.root / "rename.txt")
        (self.root / "before.txt").unlink()
        self.put("a.txt", "second\n")
        self.put("nested/new.txt", "new")
        second = self.snap.snapshot("tested")
        changes = self.snap.changes(first, second)
        self.assertEqual(changes["中文.txt"], "D")
        self.assertEqual(changes["rename.txt"], "A")
        self.assertEqual(changes["nested/new.txt"], "A")
        self.assertEqual(changes["before.txt"], "D")
        self.snap.rollback(first, self.baseline)
        self.assertEqual((self.root / "a.txt").read_bytes(), b"first\n")
        self.assertFalse((self.root / "nested").exists())
        self.assertEqual(self.git("rev-parse", f"refs/wb/{self.run.name}/backup_1").decode(), second)
        self.snap.rollback(start, self.baseline)
        self.assertEqual(self.snap.snapshot(), start)
        self.assertEqual(self.repo.baseline(), self.baseline)
        self.assertEqual(self.git("show", ":a.txt"), b"staged")
        self.assertEqual((self.root / "a.txt").read_bytes(), b"dirty\n")
        self.assertEqual(self.git("rev-parse", f"refs/wb/{self.run.name}/backup_2").decode(), first)

    def test_autocrlf_and_literal_paths(self):
        self.git("config", "core.autocrlf", "true")
        self.put("a[1].txt", "old\r\n")
        self.put("a1.txt", "old\r\n")
        start = self.snapshots()
        self.put("a[1].txt", "changed\r\n")
        self.put("a1.txt", "preserve\r\n")
        self.snap.snapshot()
        self.snap.restore_files(start, ["a[1].txt"])
        self.assertEqual((self.root / "a1.txt").read_text(), "preserve\n")
        self.assertEqual((self.root / "a[1].txt").read_text(), "old\n")
        self.snap.rollback(start, self.baseline)
        self.assertEqual(self.snap.snapshot(), start)

    def test_ignored_only_directory_preflight_no_partial_writes(self):
        start = self.snapshots()
        current = self.put("a.txt", "untouched")
        (self.root / "中文.txt").unlink()
        keep = self.put("中文.txt/keep.local", "ignored")
        with self.assertRaisesRegex(Blocked, "rollback_incomplete"):
            self.snap.rollback(start, self.baseline)
        self.assertEqual(keep.read_bytes(), b"ignored")
        self.assertEqual(current.read_bytes(), b"untouched")
        self.assertEqual(self.git("cat-file", "-t", f"refs/wb/{self.run.name}/backup_1"), b"tree")

    def test_parent_file_conflict(self):
        self.put("dir/item", "old")
        start = self.snapshots()
        (self.root / "dir/item").unlink()
        (self.root / "dir").rmdir()
        p = self.put("dir", "keep")
        with self.assertRaisesRegex(Blocked, "rollback_incomplete"):
            self.snap.rollback(start, self.baseline)
        self.assertEqual(p.read_text(), "keep")

    def test_failed_postcondition_can_retry_without_losing_backup(self):
        start = self.snapshots()
        self.put("a.txt", "changed")
        before = self.snap.snapshot()
        original = self.snap.restore_files

        def interfere(tree, paths):
            original(tree, paths)
            self.put("a.txt", "changed by another process")

        with patch.object(self.snap, "restore_files", interfere):
            with self.assertRaisesRegex(Blocked, "rollback_incomplete"):
                self.snap.rollback(start, self.baseline)
        self.snap.rollback(start, self.baseline)
        self.assertEqual(self.git("rev-parse", f"refs/wb/{self.run.name}/backup_1").decode(), before)

    def test_big_files_across_snapshots(self):
        self.snapshots()
        big = b"x" * (1024 * 1024 + 1)
        p = self.put("new.bin", "small")
        self.snap.snapshot()
        p.write_bytes(big)
        with self.assertRaisesRegex(Blocked, "untracked_large_file"):
            self.snap.snapshot()
        p.unlink()
        (self.root / "skip.local").write_bytes(big)
        self.snap.snapshot()
        (self.root / "a.txt").write_bytes(big)
        with self.assertRaisesRegex(Blocked, "untracked_large_file"):
            self.snap.snapshot()
        (self.root / "a.txt").unlink()
        self.snap.snapshot()

    def test_index_and_head_guards(self):
        self.snapshots()
        self.git("status", "--porcelain")
        self.repo.check(self.baseline)
        self.put("a.txt", "new")
        self.git("add", "a.txt")
        with self.assertRaisesRegex(Blocked, "index_changed"):
            self.repo.check(self.baseline)
        self.commit()
        with self.assertRaisesRegex(Blocked, "head_moved"):
            self.repo.check(self.baseline)

    def test_real_and_child_environment(self):
        external = str(self.base / "foreign.index")
        with patch.dict(os.environ, GIT_INDEX_FILE=external):
            self.snapshots()
            self.assertEqual(os.environ["GIT_INDEX_FILE"], external)
            self.assertFalse(Path(external).exists())
            self.assertTrue(self.repo.index.is_absolute())
            subprocess.run([sys.executable, "-c",
                            "import os; assert 'GIT_INDEX_FILE' not in os.environ"],
                           env=child_env(), check=True)

    def test_split_diff_empty_groups_and_scope(self):
        start = self.snapshots()
        self.put("uv.lock", "synthetic body")
        gen = self.snap.snapshot()
        self.assertEqual(self.snap.patch(start, start, ["uv.lock"]), (b"", b""))
        body, stat = self.snap.patch(start, gen, ["uv.lock"])
        self.assertEqual(body, b"")
        self.assertIn(b"uv.lock", stat)
        self.assertNotIn(b"synthetic body", stat)
        self.put("a.txt", "new body")
        end = self.snap.snapshot()
        body, stat = self.snap.patch(gen, end, ["uv.lock"])
        self.assertIn(b"new body", body)
        self.assertEqual(stat, b"")
        self.assertEqual(self.snap.outside(start, end, [], ["uv.lock"], []), ["a.txt"])
        self.assertEqual(self.snap.outside(start, end, [], ["uv.lock"], ["a.txt"]), [])

    def test_gitlink_rejected_in_temporary_index(self):
        self.snapshots()
        self.git("init", "-q", "nested")
        self.git("-C", "nested", "-c", "user.name=test", "-c", "user.email=test@example.invalid",
                 "commit", "-qm", "nested", "--allow-empty")
        with self.assertRaisesRegex(ValueError, "gitlink"):
            self.snap.snapshot()

    def test_dirty_gate_and_design_file(self):
        repo = Repository(self.root)
        repo.check_clean()
        self.put("docs/design.md", "draft")
        repo.check_clean("docs/design.md")
        self.put("docs/other.md", "draft")
        with self.assertRaises(ValueError):
            repo.check_clean("docs/design.md")

    def test_external_git_context_never_redirects_target(self):
        with patch.dict(os.environ, GIT_DIR=str(self.base / "foreign.git"),
                        GIT_WORK_TREE=str(self.base / "other")):
            self.snapshots()
            self.assertEqual(self.repo.common_dir, self.root / ".git")
            self.assertNotIn("GIT_DIR", child_env())

    def test_branch_guard_same_commit(self):
        self.snapshots()
        self.git("checkout", "-qb", "temporary")
        with self.assertRaisesRegex(Blocked, "head_moved"):
            self.repo.check(self.baseline)

    def test_linked_parent_refuses_rollback_before_any_write(self):
        self.put("docs/note.md", "base")
        origin = self.snapshots()
        self.put("a.txt", "keep my edit")
        external = self.base / "moved"
        (self.root / "docs").rename(external)
        (external / "note.md").write_bytes(b"external")
        link = self.root / "docs"
        if os.name == "nt":
            subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(external)],
                           check=True, stdout=subprocess.DEVNULL)
        else:
            link.symlink_to(external, target_is_directory=True)
        with self.assertRaisesRegex(Blocked, "rollback_incomplete"):
            self.snap.rollback(origin, self.baseline)
        self.assertEqual((self.root / "a.txt").read_text(), "keep my edit")
        self.assertEqual((external / "note.md").read_bytes(), b"external")

    def test_formal_exports_still_accept_ordinary_source_modules(self):
        self.put("src/secrets.py", "def demo(): return 1")
        tree = self.snapshots()
        with tempfile.TemporaryDirectory() as tmp:
            review = self.snap.review_copy(tree, Path(tmp))
            control, _ = self.snap.regression_copy(tree, tree, [], Path(tmp))
            for folder in (review, control):
                self.assertTrue((folder / "src/secrets.py").is_file())

    def test_review_copy_and_fingerprint(self):
        from src.git_ops import tree_fingerprint
        self.put("skip.local", "ignored")
        tree = self.snapshots()
        with tempfile.TemporaryDirectory() as tmp:
            copy = self.snap.review_copy(tree, Path(tmp))
            self.assertFalse((copy / ".git").exists())
            self.assertFalse((copy / "skip.local").exists())
            self.assertEqual((copy / "a.txt").read_text(), "base\n")
            before = tree_fingerprint(copy)
            (copy / "extra.txt").write_text("x", encoding="utf-8")
            self.assertNotEqual(tree_fingerprint(copy), before)
        # 直接构造历史树，单独验证导出保护，不经过新的快照前置检查。
        oid = self.git("rev-parse", "HEAD:a.txt").decode()
        idx = self.run / "historical.index"
        self.repo.git("update-index", "--add", "--cacheinfo", f"100644,{oid},demo.pem", index=idx)
        bad_tree = self.repo.git("write-tree", index=idx).decode().strip()
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, "敏感文件"):
                self.snap.review_copy(bad_tree, Path(tmp))

    def test_rejected_pin_and_tree_exists(self):
        tree = self.snapshots()
        self.snap.pin("T1_rejected", tree)
        self.assertTrue(self.snap.tree_exists(tree))
        self.assertFalse(self.snap.tree_exists("0" * 40))
        self.assertFalse(self.snap.tree_exists("not-a-tree"))
        refs = self.repo.git("for-each-ref", "--format=%(refname)", "refs/wb/").decode()
        self.assertIn(f"refs/wb/{self.run.name}/T1_rejected", refs)

    def test_regression_copy_removes_deleted_tests(self):
        self.put("app.py", "V = 0\n")
        self.put("tests/test_old.py", "assert True\n")
        start = self.snapshots()
        (self.root / "tests/test_old.py").unlink()
        self.put("app.py", "V = 1\n")
        self.put("tests/test_app.py", "assert True\n")
        candidate = self.snap.snapshot()
        with tempfile.TemporaryDirectory() as tmp:
            copy, _ = self.snap.regression_copy(
                start, candidate, ["tests/test_app.py"], Path(tmp), remove=["tests/test_old.py"],
            )
            self.assertEqual((copy / "app.py").read_text(), "V = 0\n")
            self.assertFalse((copy / "tests/test_old.py").exists())
            self.assertTrue((copy / "tests/test_app.py").is_file())

    def test_fold_candidates_filters_suffix_status_threshold_and_sorts_stably(self):
        big_del = "\n".join(f'{{"del": {i}, "tag": "removed-{i:05d}-{"d" * 40}"}}' for i in range(600)) + "\n"
        big_a = "\n".join(f'{{"row": {i}, "val": "alpha-{i:05d}-{"a" * 40}"}}' for i in range(600)) + "\n"
        big_b = "\n".join(f'{{"row": {i}, "val": "bravo-{i:05d}-{"b" * 40}"}}' for i in range(600)) + "\n"
        big_larger = '{"k": "' + ("c" * (AUTO_FOLD_MIN_BYTES + 8192)) + '"}\n'
        self.put("deleted.json", big_del)
        start = self.snapshots()
        (self.root / "deleted.json").unlink()
        self.put("small.json", '{"ok": true}\n')
        self.put("z_tie.json", big_a)
        self.put("a_tie.json", big_b)
        self.put("largest.csv", "col\n" + ("1234567890\n" * 4000))
        self.put("ignored.xml", "<root>" + ("x" * (AUTO_FOLD_MIN_BYTES + 2048)) + "</root>\n")
        self.put("ignored.svg", "<svg>" + ("x" * (AUTO_FOLD_MIN_BYTES + 2048)) + "</svg>\n")
        self.put("big_code.py", "X = '" + ("x" * (AUTO_FOLD_MIN_BYTES + 2048)) + "'\n")
        self.put("gen.json", big_larger)
        end = self.snap.snapshot()

        candidates = self.snap.fold_candidates(start, end, generated=["gen.json"])
        self.assertEqual([c[0] for c in candidates], ["largest.csv", "a_tie.json", "z_tie.json"])
        self.assertTrue(all(c[1] == "A" for c in candidates))

        body, auto_stat, folded_stat, meta = self.snap.patch_with_folded(
            start, end, ["gen.json"], candidates[:1])
        self.assertIn(b"gen.json", auto_stat)
        self.assertIn(b"largest.csv", folded_stat)
        self.assertNotIn(b"diff --git a/largest.csv", body)
        self.assertIn(b"diff --git a/big_code.py", body)
        self.assertIn(b"diff --git a/deleted.json", body)
        self.assertEqual(len(meta), 1)
        self.assertEqual(meta[0]["hash_source"], "git_blob")
        self.assertIsNone(meta[0]["before_bytes"])
        self.assertIsNone(meta[0]["before_sha256"])

    def test_fold_candidates_rejects_typechange_and_rename_to_code(self):
        big = '{"k": "' + ("v" * (AUTO_FOLD_MIN_BYTES + 2048)) + '"}\n'
        self.put("rename_me.json", big)
        self.put("type_me.json", "before\n")
        start = self.snapshots()
        # 数据文件改名为源码文件：changes(--no-renames) 拆为 D(rename_me.json) + A(rename_me.py)，均不可折叠
        (self.root / "rename_me.json").rename(self.root / "rename_me.py")
        end_rename = self.snap.snapshot()
        self.assertEqual(self.snap.fold_candidates(start, end_rename, generated=[]), [])

        # 在临时索引中构造 100644 -> 120000 类型变化（不依赖系统符号链接权限）
        idx = self.run / "typechange.index"
        self.repo.git("read-tree", start, index=idx)
        target_oid = self.repo.git("hash-object", "-w", "--stdin",
                                   data=b"link_target.json").decode().strip()
        self.repo.git("update-index", "--cacheinfo", f"120000,{target_oid},type_me.json", index=idx)
        type_tree = self.repo.git("write-tree", index=idx).decode().strip()
        self.assertEqual(self.snap.changes(start, type_tree)["type_me.json"], "T")
        self.assertEqual(self.snap.fold_candidates(start, type_tree, generated=[]), [])

    def test_patch_with_folded_hashes_match_git_blob_under_autocrlf(self):
        self.git("config", "core.autocrlf", "true")
        before_lf = ("{\"v\": \"" + ("0" * 80) + "\"}\n") * 500
        after_lf = ("{\"v\": \"" + ("1" * 80) + "\"}\n") * 500
        self.put("records.jsonl", before_lf.replace("\n", "\r\n"))
        start = self.snapshots()
        self.put("records.jsonl", after_lf.replace("\n", "\r\n"))
        end = self.snap.snapshot()

        disk_bytes = (self.root / "records.jsonl").read_bytes()
        self.assertGreater(len(disk_bytes), len(after_lf.encode()))
        candidates = self.snap.fold_candidates(start, end, generated=[])
        self.assertEqual([c[0] for c in candidates], ["records.jsonl"])
        _, _, _, meta = self.snap.patch_with_folded(start, end, [], candidates)
        item = meta[0]
        self.assertEqual(item["status"], "M")
        self.assertEqual(item["hash_source"], "git_blob")
        self.assertEqual(item["base_tree"], start)
        self.assertEqual(item["tested_tree"], end)
        self.assertEqual(item["before_bytes"], len(before_lf.encode()))
        self.assertEqual(item["after_bytes"], len(after_lf.encode()))
        self.assertEqual(item["before_sha256"], hashlib.sha256(before_lf.encode()).hexdigest())
        self.assertEqual(item["after_sha256"], hashlib.sha256(after_lf.encode()).hexdigest())
        self.assertNotEqual(item["after_bytes"], len(disk_bytes))

    def test_fold_candidates_excludes_renamed_data_files_and_defers_blob_reads(self):
        lines_a = [f'{{"i": {i}, "v": "{"a" * 80}"}}' for i in range(800)]
        lines_m = [f'{{"i": {i}, "v": "{"m" * 80}"}}' for i in range(600)]
        self.put("a.json", "\n".join(lines_a) + "\n")
        self.put("m_old.json", "\n".join(lines_m) + "\n")
        start = self.snapshots()

        (self.root / "a.json").rename(self.root / "b.json")
        (self.root / "m_old.json").unlink()
        lines_m[0] = '{"i": 0, "v": "edited"}'
        self.put("m_new.json", "\n".join(lines_m) + "\n")
        self.put("small.json", '{"ok": true}\n')
        self.put("c.json", '{"k": "' + ("c" * (AUTO_FOLD_MIN_BYTES + 16384)) + '"}\n')
        end = self.snap.snapshot()

        cat_calls = []
        real_git = self.snap._git

        def spy_git(*args, **kwargs):
            if args and args[0] == "cat-file":
                cat_calls.append(args)
            return real_git(*args, **kwargs)

        with patch.object(self.snap, "_git", side_effect=spy_git):
            candidates = self.snap.fold_candidates(start, end, generated=[])
            self.assertEqual([c[0] for c in candidates], ["c.json"])
            self.assertEqual(cat_calls, [])
            body, _, _, meta = self.snap.patch_with_folded(start, end, [], candidates)
            self.assertEqual(len(cat_calls), 1)
        self.assertIn(b"rename from a.json", body)
        self.assertIn(b"rename to b.json", body)
        self.assertIn(b"rename from m_old.json", body)
        self.assertIn(b"rename to m_new.json", body)
        self.assertNotIn(b"diff --git a/c.json", body)
        self.assertEqual([m["path"] for m in meta], ["c.json"])

    def test_fold_candidates_excludes_rename_across_generated_files(self):
        payload = "\n".join(f'{{"k": {i}, "v": "{"g" * 80}"}}' for i in range(500)) + "\n"
        self.put("gen.json", payload)
        start = self.snapshots()
        (self.root / "gen.json").rename(self.root / "data.json")
        end = self.snap.snapshot()
        self.assertEqual(self.snap.fold_candidates(start, end, generated=["gen.json"]), [])

    def test_fold_candidates_excludes_executable_and_mode_changed_data_files(self):
        before = "\n".join(f'{{"k": {i}, "v": "{"0" * 80}"}}' for i in range(500)) + "\n"
        after = "\n".join(f'{{"k": {i}, "v": "{"1" * 80}"}}' for i in range(500)) + "\n"
        self.put("chmod_me.json", before)
        start = self.snapshots()

        # 在临时索引中构造 100644 -> 100755 修改与 100755 新增（跨平台不依赖文件系统可执行位）
        idx = self.run / "mode.index"
        self.repo.git("read-tree", start, index=idx)
        after_oid = self.repo.git("hash-object", "-w", "--stdin", data=after.encode()).decode().strip()
        self.repo.git("update-index", "--cacheinfo", f"100755,{after_oid},chmod_me.json", index=idx)
        self.repo.git("update-index", "--add", "--cacheinfo", f"100755,{after_oid},exec_new.json", index=idx)
        end = self.repo.git("write-tree", index=idx).decode().strip()
        self.assertEqual(self.snap.fold_candidates(start, end, generated=[]), [])

    def test_fold_candidates_excludes_file_directory_replacement_both_directions(self):
        big_json = "\n".join(
            f'{{"row": {i}, "payload": "data-{i:05d}-{"d" * 40}"}}' for i in range(600)
        ) + "\n"
        big_code = "\n".join(
            f"def func_{i:04d}(): return {i} + {i * 3}  # code_{i:05d}_{'c' * 30}" for i in range(600)
        ) + "\n"
        self.put("records", "old file\n")
        self.put("gen_dir", "old generated file\n")
        self.put("small_target.json/old.py", big_code)
        self.put("big_target.json/old.txt", "old entry\n")
        self.put("gen_target.json/auto.lock", "old lock\n")
        start = self.snapshots()

        # 正向：文件替换为同名目录（含嵌套路径及 generated_files 冲突）
        (self.root / "records").unlink()
        self.put("records/nested/new.json", big_json)
        (self.root / "gen_dir").unlink()
        self.put("gen_dir/new.json", big_json)

        # 反向：目录替换为同名数据文件（含小文件被大源码删改放大、大文件自身冲突及 generated_files 冲突）
        (self.root / "small_target.json/old.py").unlink()
        (self.root / "small_target.json").rmdir()
        self.put("small_target.json", '{"small": 1}\n')
        (self.root / "big_target.json/old.txt").unlink()
        (self.root / "big_target.json").rmdir()
        self.put("big_target.json", big_json)
        (self.root / "gen_target.json/auto.lock").unlink()
        (self.root / "gen_target.json").rmdir()
        self.put("gen_target.json", big_json)

        # 无前缀冲突的同批次大型数据文件仍应正常入选并被折叠
        self.put("unrelated.json", big_json)
        end = self.snap.snapshot()

        generated = ["gen_dir", "gen_target.json/auto.lock"]
        candidates = self.snap.fold_candidates(start, end, generated=generated)
        self.assertEqual([c[0] for c in candidates], ["unrelated.json"])
        body, _, folded_stat, meta = self.snap.patch_with_folded(start, end, generated, candidates)
        self.assertNotIn(b"diff --git a/unrelated.json", body)
        self.assertIn(b"diff --git a/records/nested/new.json", body)
        self.assertIn(b"diff --git a/small_target.json ", body)
        self.assertIn(b"unrelated.json", folded_stat)
        self.assertNotIn(b"old.py", folded_stat)
        self.assertEqual([m["path"] for m in meta], ["unrelated.json"])

    def test_baseline_and_snapshot_caches_invalidate_on_real_changes(self):
        start = self.snapshots()
        self.assertIsNotNone(self.baseline.branch)

        # 索引未变化时重复 baseline() 应跳过 ls-files，且修改索引或切换 detached HEAD 仍能检出
        calls = []
        real_repo_git = self.repo.git

        def spy_repo_git(*args, **kwargs):
            calls.append(args[0] if args else "")
            return real_repo_git(*args, **kwargs)

        with patch.object(self.repo, "git", side_effect=spy_repo_git):
            self.assertEqual(self.repo.baseline(), self.baseline)
            self.assertNotIn("ls-files", calls)
            self.put("a.txt", "staged-edit\n")
            self.git("add", "a.txt")
            calls.clear()
            with self.assertRaisesRegex(Blocked, "index_changed"):
                self.repo.check(self.baseline)
            self.assertIn("ls-files", calls)

        self.git("reset", "--hard", "-q")
        self.git("checkout", "--detach", "-q", "HEAD")
        detached = self.repo.baseline()
        self.assertIsNone(detached.branch)
        self.assertEqual(detached.head, self.baseline.head)
        with self.assertRaisesRegex(Blocked, "head_moved"):
            self.repo.check(self.baseline)

        # 工作区无变更时重复 snapshot() 应跳过 update-index/write-tree；改动或外部改写 tmp.index 立即失效
        snap_calls = []
        real_snap_git = self.snap._git

        def spy_snap_git(*args, **kwargs):
            snap_calls.append(args[0] if args else "")
            return real_snap_git(*args, **kwargs)

        with patch.object(self.snap, "_git", side_effect=spy_snap_git):
            self.assertEqual(self.snap.snapshot(), start)
            self.assertEqual(snap_calls, ["ls-files"])
            snap_calls.clear()
            self.put("a.txt", "mutated\n")
            changed = self.snap.snapshot()
            self.assertNotEqual(changed, start)
            self.assertIn("update-index", snap_calls)
            self.assertNotIn("add", snap_calls)
            self.assertIn("write-tree", snap_calls)

        # 外部重置 tmp.index 即使工作区无变化也须重算
        self.repo.git("read-tree", start, index=self.snap.index)
        self.assertEqual(self.snap.snapshot(), changed)

        # changes() 缓存返回独立字典副本，且对不存在的 tree 仍报错
        first = self.snap.changes(start, changed)
        self.assertEqual(first, {"a.txt": "M"})
        first["fake.txt"] = "A"
        self.assertEqual(self.snap.changes(start, changed), {"a.txt": "M"})
        with self.assertRaises(subprocess.CalledProcessError):
            self.snap.changes("0" * 40, "0" * 40)
