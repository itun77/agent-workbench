import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.git_ops import Repository, Snapshots, child_env
from src.models import Blocked


class GitFixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "临时 project"
        self.root.mkdir()
        self.run = self.base / "runs" / "20260101-001"
        self.run.mkdir(parents=True)
        clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        clean.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        env = patch.dict(os.environ, clean, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.git("init", "-q")
        self.git("config", "user.name", "WB test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "core.autocrlf", "false")
        self.put(".gitignore", "*.local\n")
        self.put("a.txt", "base\n")
        self.put("中文.txt", "initial\n")
        self.commit()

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


class SnapshotTests(GitFixture):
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
        self.put(".env", "SECRET=1")
        bad_tree = self.snap.snapshot()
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
