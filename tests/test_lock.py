import json
import subprocess
import sys
from pathlib import Path

from src.git_ops import Repository
from src.lock import Busy, RepoLock, allocate_run, file_lock

if __package__:
    from .test_git_ops import GitFixture
else:
    from test_git_ops import GitFixture


class Locks(GitFixture):
    day = "20260101"

    def child(self, script, *args):
        return subprocess.run([sys.executable, "-B", "-c", script, *args],
                              cwd=Path(__file__).resolve().parents[1],
                              capture_output=True, text=True)

    def test_process_lock_survives_contention_and_releases_on_exit(self):
        path = self.run / "run.lock"
        code = """
from src.lock import file_lock, Busy
import sys, os
from pathlib import Path
try:
    with file_lock(Path(sys.argv[1])):
        os._exit(17)
except Busy:
    sys.exit(8)
"""
        with file_lock(path):
            child = self.child(code, path)
            self.assertEqual(child.returncode, 8, child.stderr)
        child = self.child(code, path)
        self.assertEqual(child.returncode, 17, child.stderr)
        with file_lock(path):
            self.assertTrue(path.exists())

    def test_live_initialization_then_paused_and_release(self):
        repo = Repository(self.root)
        claim = RepoLock(repo.common_dir, self.run, self.root)
        other = allocate_run(self.base)
        code = """
import sys
from pathlib import Path
from src.lock import RepoLock, Busy, file_lock
common, run, workspace = map(Path, sys.argv[1:])
lock = RepoLock(common, run, workspace)
with file_lock(run / 'run.lock'):
    try:
        lock.acquire()
    except Busy:
        print(lock.status())
        sys.exit(8)
"""
        with file_lock(self.run / "run.lock"):
            claim.acquire()
            result = self.child(code, repo.common_dir, other, self.root)
            self.assertEqual(result.returncode, 8, result.stderr)
            self.assertIn("initializing", result.stdout)
        self.assertEqual(claim.status(), "interrupted")
        with self.assertRaises(Busy):
            RepoLock(repo.common_dir, other, self.root).release()
        for status in ["READY", "WAITING_MANUAL", "PAUSED"]:
            (self.run / "state.json").write_text(json.dumps({"status": status}))
            self.assertEqual(claim.status(), status)
            with self.assertRaises(Busy):
                RepoLock(repo.common_dir, other, self.root).acquire()
        with file_lock(self.run / "run.lock"):
            claim.release()
        self.assertFalse((repo.common_dir / "wb.lock").exists())

    def test_linked_worktree_shares_lock(self):
        linked = self.base / "linked"
        self.git("worktree", "add", "-q", "--detach", str(linked))
        repo, peer = Repository(self.root), Repository(linked)
        self.assertEqual(repo.common_dir, peer.common_dir)
        self.assertNotEqual(repo.index, peer.index)
        self.assertIsNone(peer.baseline().branch)
        with file_lock(self.run / "run.lock"):
            owner = RepoLock(repo.common_dir, self.run, self.root)
            owner.acquire()
            with self.assertRaises(Busy):
                RepoLock(peer.common_dir, allocate_run(self.base), linked).acquire()
            owner.release()

    def test_global_ids_skip_history_and_existing_directories(self):
        data = self.base / "data"
        data.mkdir()
        (data / "history.jsonl").write_text(json.dumps({"run_id": f"{self.day}-002"}) + "\n")
        self.assertEqual(allocate_run(self.base, self.day).name, f"{self.day}-003")
        self.assertEqual(allocate_run(self.base, self.day).name, f"{self.day}-004")

    def test_allocate_run_creates_missing_home_directory(self):
        fresh = self.base / "new_user" / "home"
        self.assertFalse(fresh.exists())
        folder = allocate_run(fresh, self.day)
        self.assertEqual(folder, fresh / "runs" / f"{self.day}-001")
        self.assertTrue(folder.is_dir())
        self.assertTrue((fresh / "runs/history.lock").exists())
