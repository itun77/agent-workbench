import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().with_name("parallel.py")

PASSING = """import unittest

class A(unittest.TestCase):
    def test_one(self):
        self.assertTrue(True)

    def test_two(self):
        self.assertEqual(1 + 1, 2)

    @unittest.skip("示例跳过")
    def test_skip(self):
        pass
"""

FAILING = """import unittest

class B(unittest.TestCase):
    def test_fail(self):
        self.assertEqual(1, 2, "FAIL_MARK")

    def test_error(self):
        raise RuntimeError("ERROR_MARK")
"""


class ParallelRunner(unittest.TestCase):
    def run_script(self, files, jobs=2):
        with tempfile.TemporaryDirectory() as tmp:
            for name, body in files.items():
                (Path(tmp) / name).write_text(body, encoding="utf-8")
            env = dict(os.environ, PYTHONIOENCODING="utf-8")
            return subprocess.run([sys.executable, "-B", str(SCRIPT), "-j", str(jobs), "-s", tmp],
                                  capture_output=True, text=True, encoding="utf-8", env=env)

    def test_serial_profiles_git_in_current_process(self):
        body = """import multiprocessing
import subprocess
import unittest

class Demo(unittest.TestCase):
    def test_git(self):
        self.assertIsNone(multiprocessing.parent_process())
        self.assertIn(b"git version", subprocess.check_output(["git", "--version"]))
        with self.assertRaises(subprocess.CalledProcessError):
            subprocess.run(["git", "--invalid-demo-option"], check=True, capture_output=True)
"""
        proc = self.run_script({"test_demo.py": body, "test_a.py": PASSING}, jobs=1)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("Ran 4 tests", proc.stdout)
        self.assertIn("OK (skipped=1)", proc.stdout)
        self.assertRegex(proc.stdout, r"Git: 2 calls in \d+\.\d+s")
        self.assertIn("test_demo.Demo.test_git", proc.stdout)
        self.assertNotIn("--invalid-demo-option", proc.stdout)

    def test_serial_preserves_failure_status(self):
        proc = self.run_script({"test_b.py": FAILING}, jobs=1)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("FAILED (failures=1, errors=1)", proc.stdout)
        self.assertIn("FAIL_MARK", proc.stdout)
        self.assertIn("ERROR_MARK", proc.stdout)

    def test_all_passing_reports_ok_with_skips(self):
        proc = self.run_script({"test_a.py": PASSING})
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("Ran 3 tests", proc.stdout)
        self.assertIn("OK (skipped=1)", proc.stdout)

    def test_failures_and_errors_are_reported_and_exit_nonzero(self):
        proc = self.run_script({"test_a.py": PASSING, "test_b.py": FAILING})
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("Ran 5 tests", proc.stdout)
        self.assertIn("FAILED (failures=1, errors=1, skipped=1)", proc.stdout)
        self.assertIn("FAIL: test_fail (test_b.B.test_fail)", proc.stdout)
        self.assertIn("FAIL_MARK", proc.stdout)
        self.assertIn("ERROR_MARK", proc.stdout)

    def test_import_failure_during_discovery_exits_nonzero(self):
        proc = self.run_script({"test_broken.py": "import missing_module_for_parallel_test\n"})
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("missing_module_for_parallel_test", proc.stderr)
