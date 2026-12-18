"""Collect phase outcomes in the scratch pytest child. No application imports in the parent.

This file is executed as source text ("python -P -c <source> <fd> <pytest args>") inside
the scratch tree, so it must depend on nothing but the standard library and pytest.

Each collected case reports its setup/call/teardown outcomes. A failing call counts as an
"assertion" only when the traceback ends in the test function itself on a line inside a real
assert statement (or a pytest.raises block that did not raise), as verified by parsing the test
module's AST. Any other failure is attributed to the sha256 of the project file whose frame raised,
so the parent can credit only exceptions raised from production files the patch changed.
"""

import ast
import hashlib
import json
import os
import sys
from pathlib import Path


def main():
    import pytest

    report_fd = int(sys.argv[1])
    sys.argv = ["pytest", *sys.argv[2:]]
    sys.path.insert(0, os.getcwd())
    root = Path.cwd()
    encode = json.JSONEncoder(allow_nan=False).encode
    write = os.write
    reporters = (json.dump, json.dumps, sys.exit)
    rows = {}
    problems = set()
    finished = []

    import _pytest

    internals = Path(_pytest.__file__).resolve().parent

    def test_side(path, root, item):
        if path == Path(str(item.path)).absolute():
            return True
        parts = path.relative_to(root).parts
        name = parts[-1]
        return (any(p in ("tests", "test", "testing") for p in parts[:-1]) or name.startswith("test_")
                or name.endswith("_test.py") or name == "conftest.py")

    def assertion(item, info):
        frames = list(info.traceback)
        left_via = None
        if isinstance(info.value, pytest.fail.Exception):
            # pytest.raises reports "DID NOT RAISE" from its own frames. Only pytest's
            # internals may sit between the test body and that failure.
            while frames and Path(str(frames[-1].path)).resolve().is_relative_to(internals):
                left_via = frames.pop()
        if not frames:
            return False
        frame = frames[-1]
        if Path(str(frame.path)).absolute() != item.path or frame.name != getattr(
            item, "originalname", None
        ):
            return False
        # The exception itself is not evidence that an assertion ran.
        node = ast.parse(item.path.read_bytes())
        at = frame.lineno + 1
        if isinstance(info.value, AssertionError):
            return any(
                isinstance(n, ast.Assert) and n.lineno <= at <= n.end_lineno
                for n in ast.walk(node)
            )
        if isinstance(info.value, pytest.fail.Exception) and str(info.value).startswith(
            "DID NOT RAISE "
        ):
            # The frame that left the test must be pytest.raises' own __exit__. A forged
            # pytest.fail("DID NOT RAISE ...") inside some other with-block leaves through
            # pytest.fail instead, and is not a failed raises check.
            if left_via is None or left_via.name != "__exit__":
                return False
            if Path(str(left_via.path)).resolve().name != "raises.py":
                return False
            return any(
                isinstance(n, ast.With) and n.lineno == at for n in ast.walk(node)
            )
        return False

    class Observer:
        def pytest_deselected(self, items):
            if items:
                problems.add("deselected")

        def pytest_collectreport(self, report):
            if not report.passed:
                problems.add("collection")

        def pytest_collection_finish(self, session):
            for item in session.items:
                key = item.nodeid
                if key in rows:
                    problems.add("duplicate")
                rows[key] = []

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
                            path = Path(str(frame.path)).absolute()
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
            rows[item.nodeid].append([call.when, outcome])
            return report

    rc = int(pytest.main(sys.argv[1:], plugins=[Observer()]))
    if finished != [rc] or any(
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
