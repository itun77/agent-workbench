"""并行运行单元测试：按用例分发到多个进程，发现与导入方式同 python -m unittest discover -s tests。

测试耗时主要花在启动 git 子进程上，串行全量很慢；用例之间各自使用临时目录，可按进程并行。
用法：python tests/parallel.py [-j 进程数] [-s 起始目录]
"""
import argparse
import os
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


def main(argv=None):
    parser = argparse.ArgumentParser(description="并行运行单元测试")
    parser.add_argument("-j", "--jobs", type=int, default=min(8, os.cpu_count() or 1), help="工作进程数")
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
