"""Collect phase outcomes in the scratch pytest child. No application imports in the parent.

This file is executed as source text ("python -P -c <source> <fd> <pytest args>") inside
the scratch tree, so it must depend on nothing but the standard library and pytest.

Each collected case reports its setup/call/teardown outcomes (plus any pytest 9 native subtest
reports recorded inside the call phase). A failing call or subtest counts as an "assertion"
only when the traceback stays within the test module from the test function down to a real
assert statement, a stdlib unittest.TestCase assert* call/context manager, or a pytest.raises
block that did not raise, as verified by parsing the test module's AST. Any other failure is
attributed to the sha256 of the project file whose frame raised, so the parent can credit only
exceptions raised from production files the patch changed.
"""

import ast
import hashlib
import json
import os
import sys
import unittest
from pathlib import Path


def main():
    import pytest

    report_fd = int(sys.argv[1])
    sys.argv = ["pytest", *sys.argv[2:]]
    sys.path.insert(0, os.getcwd())
    root = Path.cwd().resolve()
    encode = json.JSONEncoder(allow_nan=False).encode
    write = os.write
    reporters = (json.dump, json.dumps, sys.exit)
    rows = {}
    pending = {}
    problems = set()
    finished = []

    import _pytest

    internals = Path(_pytest.__file__).resolve().parent
    unittest_dir = Path(unittest.__file__).resolve().parent
    unittest_files = frozenset({unittest_dir / "case.py", unittest_dir / "_log.py"})
    try:
        from _pytest.subtests import SubtestReport
    except ImportError:
        SubtestReport = ()

    def test_side(path, root, item):
        if path == Path(str(item.path)).absolute():
            return True
        parts = path.relative_to(root).parts
        name = parts[-1]
        return (any(p in ("tests", "test", "testing") for p in parts[:-1]) or name.startswith("test_")
                or name.endswith("_test.py") or name == "conftest.py")

    def is_assert_call(expr):
        return (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Attribute)
            and expr.func.attr.startswith("assert")
        )

    def with_header_at(n, at):
        return isinstance(n, ast.With) and (
            n.lineno <= at <= max(witem.context_expr.end_lineno for witem in n.items)
        )

    def is_pytest_raises_exit(left_via, node, at):
        # The frame that left the test must be pytest.raises' own __exit__. A forged
        # pytest.fail("DID NOT RAISE ...") inside some other with-block leaves through
        # pytest.fail instead, and is not a failed raises check.
        if left_via is None or left_via.name != "__exit__":
            return False
        if Path(str(left_via.path)).resolve().name != "raises.py":
            return False
        return any(with_header_at(n, at) for n in ast.walk(node))

    def assertion(item, info):
        frames = list(info.traceback)
        left_via = None
        left_pytest = False
        left_unittest = False
        if isinstance(info.value, pytest.fail.Exception):
            # pytest.raises reports "DID NOT RAISE" from its own frames. Only pytest's
            # internals may sit between the test body and that failure.
            while frames and Path(str(frames[-1].path)).resolve().is_relative_to(internals):
                left_via = frames.pop()
        elif isinstance(info.value, AssertionError):
            # pytest.raises(..., match=/check=) raises AssertionError from _pytest/raises.py.
            while frames and Path(str(frames[-1].path)).resolve().is_relative_to(internals):
                left_via = frames.pop()
                left_pytest = True
            # Stdlib unittest.TestCase assertions raise AssertionError from unittest/{case,_log}.py.
            while frames and Path(str(frames[-1].path)).resolve() in unittest_files:
                left_via = frames.pop()
                left_unittest = True
        if not frames:
            return False
        item_path = Path(str(item.path)).resolve()
        originalname = getattr(item, "originalname", None)
        entry = None
        for idx, fr in enumerate(frames):
            if Path(str(fr.path)).resolve() == item_path and fr.name == originalname:
                entry = idx
                break
        if entry is None:
            return False
        if any(Path(str(fr.path)).resolve() != item_path for fr in frames[entry:]):
            return False
        frame = frames[-1]
        # The exception itself is not evidence that an assertion ran.
        node = ast.parse(item_path.read_bytes())
        at = frame.lineno + 1
        if isinstance(info.value, AssertionError):
            if left_pytest:
                return is_pytest_raises_exit(left_via, node, at)
            if left_unittest:
                if left_via.name.startswith("assert"):
                    return any(
                        is_assert_call(n) and n.lineno <= at <= n.end_lineno
                        for n in ast.walk(node)
                    )
                if left_via.name == "__exit__":
                    return any(
                        with_header_at(n, at)
                        and any(is_assert_call(witem.context_expr) for witem in n.items)
                        for n in ast.walk(node)
                    )
                return False
            if any(
                isinstance(n, ast.Raise) and n.lineno <= at <= n.end_lineno
                for n in ast.walk(node)
            ):
                return False
            return any(
                isinstance(n, ast.Assert) and n.lineno <= at <= n.end_lineno
                for n in ast.walk(node)
            )
        if isinstance(info.value, pytest.fail.Exception) and str(info.value).startswith(
            "DID NOT RAISE "
        ):
            return is_pytest_raises_exit(left_via, node, at)
        return False

    class Observer:
        def pytest_deselected(self, items):
            if items:
                problems.add("deselected")

        def pytest_collectreport(self, report):
            if not report.passed:
                problems.add("collection_skipped" if report.skipped else "collection")

        def pytest_collection_finish(self, session):
            for item in session.items:
                key = item.nodeid
                if key in rows:
                    problems.add("duplicate")
                rows[key] = []
                pending[key] = []

        def pytest_sessionfinish(self, session, exitstatus):
            finished.append(int(exitstatus))

        @pytest.hookimpl(wrapper=True)
        def pytest_runtest_makereport(self, item, call):
            report = yield
            outcome = "pass"
            if report.skipped or hasattr(report, "wasxfail"):
                outcome = "skipped"
            elif report.failed or call.excinfo is not None:
                outcome = "error"
                if call.when == "call" and report.failed and call.excinfo:
                    if assertion(item, call.excinfo):
                        outcome = "assertion"
                    else:
                        # Keep the project frame identity private, even for a
                        # standard-library exception reached from production.
                        origin = None
                        for frame in reversed(call.excinfo.traceback):
                            path = Path(str(frame.path)).resolve()
                            if path.is_relative_to(root) and path.is_file():
                                origin = path
                                rel = path.relative_to(root).as_posix()
                                outcome = hashlib.sha256(rel.encode()).hexdigest()
                                break
                        # A non-assertion exception raised from test code (for example a
                        # KeyError while inspecting a return value). Red-first never credits
                        # it; mutant runs may, once setup and teardown are known to pass.
                        if origin is not None and test_side(origin, root, item) and not isinstance(
                            call.excinfo.value, (ImportError, SyntaxError)
                        ):
                            outcome = "callfail"
            queue = pending.get(item.nodeid)
            if queue is None:
                problems.add("incomplete")
            else:
                queue.append((call.when, outcome))
            return report

        def pytest_runtest_logreport(self, report):
            key = report.nodeid
            queue = pending.get(key)
            if not queue:
                problems.add("incomplete")
                return
            when, outcome = queue.pop(0)
            if when != report.when:
                problems.add("incomplete")
                return
            if isinstance(report, SubtestReport):
                if report.when != "call":
                    problems.add("incomplete")
                    return
                rows[key].append(["subtest", outcome])
            else:
                rows[key].append([when, outcome])

    rc = int(pytest.main(sys.argv[1:], plugins=[Observer()]))
    if finished != [rc] or any(pending.values()) or any(
        a is not b for a, b in zip(reporters, (json.dump, json.dumps, sys.exit))
    ):
        problems.add("incomplete")
    data = {
        hashlib.sha256(name.encode()).hexdigest(): steps for name, steps in rows.items()
    }
    payload = encode([rc, sorted(problems), data]).encode()
    if len(payload) <= 4 * 1024 * 1024:
        write(report_fd, payload)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
