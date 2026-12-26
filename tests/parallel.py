"""运行单元测试，发现与导入方式同 python -m unittest discover -s tests。

指定 -j 1 在当前进程串行执行，统计慢用例和本进程通过 subprocess.run 及其封装发起的 Git 调用。
用法：python tests/parallel.py [-j 进程数] [-s 起始目录]
"""
import argparse
import os
import subprocess
import sys
import time
import unittest
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LINE = "-" * 70


def _init(start):
    # 与 discover 一致：起始目录在最前，仓库根目录供 from src import ... 使用。
    for path in (str(ROOT), start):
        if path in sys.path:
            sys.path.remove(path)
        sys.path.insert(0, path)


def _ids(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _ids(item)
        else:
            yield item.id()


def _run(test_id):
    result = unittest.TestResult()
    unittest.defaultTestLoader.loadTestsFromName(test_id).run(result)
    return {
        "run": result.testsRun,
        "failures": [(str(test), text) for test, text in result.failures],
        "errors": [(str(test), text) for test, text in result.errors],
        "skipped": len(result.skipped),
        "expected": len(result.expectedFailures),
        "unexpected": [str(test) for test in result.unexpectedSuccesses],
    }


def _serial(suite):
    from unittest.mock import patch

    durations = []
    calls = 0
    git_time = 0.0
    run = subprocess.run

    def timed_run(*args, **kwargs):
        nonlocal calls, git_time
        cmd = args[0] if args else kwargs.get("args")
        if not (isinstance(cmd, (list, tuple)) and cmd
                and os.path.basename(str(cmd[0])).lower() in {"git", "git.exe"}):
            return run(*args, **kwargs)
        calls += 1
        start = time.perf_counter()
        try:
            return run(*args, **kwargs)
        finally:
            git_time += time.perf_counter() - start

    class TimedResult(unittest.TextTestResult):
        def startTest(self, test):
            super().startTest(test)
            self.before = time.perf_counter(), calls, git_time

        def stopTest(self, test):
            start, count, seconds = self.before
            durations.append((time.perf_counter() - start, test.id(), calls - count, git_time - seconds))
            super().stopTest(test)

    # 保留 unittest 的类级和模块级夹具，仅在本次串行运行期间计时。
    with patch.object(subprocess, "run", timed_run):
        result = unittest.TextTestRunner(stream=sys.stdout, resultclass=TimedResult).run(suite)
    print(f"Git: {calls} calls in {git_time:.3f}s (jobs=1, current process)")
    print("Slowest tests:")
    for elapsed, name, count, seconds in sorted(durations, reverse=True)[:10]:
        print(f"  {elapsed:.3f}s  Git: {count} calls in {seconds:.3f}s  {name}")
    return 0 if result.wasSuccessful() else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description="运行单元测试")
    parser.add_argument("-j", "--jobs", type=int, default=min(8, os.cpu_count() or 1),
                        help="工作进程数，1 表示在当前进程串行运行并统计耗时")
    parser.add_argument("-s", "--start", default=str(ROOT / "tests"), help="测试发现起始目录")
    args = parser.parse_args(argv)
    if args.jobs < 1:
        parser.error("-j 必须为正整数")
    start = str(Path(args.start).resolve())
    _init(start)
    loader = unittest.TestLoader()
    suite = loader.discover(start)
    if loader.errors:
        for error in loader.errors:
            print(error, file=sys.stderr)
        return 1
    if args.jobs == 1:
        return _serial(suite)
    ids = list(_ids(suite))
    began = time.perf_counter()
    total = dict(run=0, failures=[], errors=[], skipped=0, expected=0, unexpected=[])
    with ProcessPoolExecutor(args.jobs, initializer=_init, initargs=(start,)) as pool:
        for future in as_completed([pool.submit(_run, test_id) for test_id in ids]):
            part = future.result()
            mark = "E" if part["errors"] else "F" if part["failures"] or part["unexpected"] else (
                "s" if part["skipped"] else ".")
            print(mark, end="", flush=True)
            for key, value in part.items():
                total[key] += value
    elapsed = time.perf_counter() - began
    print()
    for kind, key in (("ERROR", "errors"), ("FAIL", "failures")):
        for name, text in sorted(total[key]):
            print("=" * 70, f"{kind}: {name}", LINE, text, sep="\n")
    print(LINE, f"Ran {total['run']} tests in {elapsed:.3f}s (jobs={args.jobs})", "", sep="\n")
    bad = [f"{label}={len(total[key])}" for label, key in
           (("failures", "failures"), ("errors", "errors"), ("unexpected successes", "unexpected")) if total[key]]
    good = [f"{label}={total[key]}" for label, key in
            (("skipped", "skipped"), ("expected failures", "expected")) if total[key]]
    if bad:
        print(f"FAILED ({', '.join(bad + good)})")
        return 1
    print("OK" + (f" ({', '.join(good)})" if good else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
