"""A successful process and a completed test run are different facts.

observe() runs pytest through pytest_observer in a child process and accepts only a strict,
bounded case record: every case must have passed setup and teardown, and every failing call
(or pytest 9 native subtest) must be a verified assertion or an exception raised from a named
production file. A completed call-phase exception raised from test code is recorded as
"callfail" (never as red-first evidence) so mutant runs can tell it apart from setup,
collection or import trouble.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from mark_skeptic.proc import Proc, run

_OBSERVER = Path(__file__).with_name("pytest_observer.py").read_text()
_LIMIT = 4 * 1024 * 1024
_PYTHON = re.compile(r"python(\d+(\.\d+)?)?(\.exe)?")
DEFAULT_PYTHON = "python3"


@dataclass(frozen=True)
class SubtestCounts:
    """Separate subtest totals so subtests never inflate parent test case counts."""
    passed: int = 0
    failed: int = 0
    skipped: int = 0

    @property
    def total(self) -> int:
        return self.passed + self.failed + self.skipped


@dataclass(frozen=True)
class CaseRun(Proc):
    outcome: str = "incomplete"  # pass | assertion | production | callfail | incomplete | unsupported
    cases: frozenset[str] = frozenset()
    subtests: SubtestCounts = field(default_factory=SubtestCounts)
    detail: str = ""

    @property
    def ok(self):
        return self.rc == 0 and self.outcome == "pass" and bool(self.cases)


def _classify(proc, raw, changed, *, allow_skipped: bool = False, allow_deselected: bool = False):
    invalid = CaseRun(proc.rc, proc.out)
    skipped_invalid = CaseRun(
        proc.rc, proc.out, detail="skipped test(s) not allowed in targeted verification"
    )
    if not raw or len(raw) > _LIMIT or proc.rc not in (0, 1):
        return invalid
    try:
        rc, problems, rows = json.loads(raw)
        if (
            type(rc) is not int
            or rc != proc.rc
            or not isinstance(problems, list)
            or not all(isinstance(p, str) for p in problems)
            or not all(
                (allow_deselected and p == "deselected") or (allow_skipped and p == "collection_skipped")
                for p in problems
            )
            or not rows
            or not isinstance(rows, dict)
        ):
            return invalid
        production = {hashlib.sha256(path.encode()).hexdigest() for path in changed}
        failures: set[str] = set()
        executed_cases: set[str] = set()
        passed_cases: set[str] = set()
        sub_passed = sub_failed = sub_skipped = 0
        for name, steps in rows.items():
            if (
                not re.fullmatch("[a-f0-9]{64}", name)
                or not isinstance(steps, list)
                or len(steps) < 2
                or not all(
                    isinstance(step, list) and len(step) == 2
                    and isinstance(step[0], str) and isinstance(step[1], str)
                    for step in steps
                )
                or steps[0][0] != "setup"
                or steps[-1] != ["teardown", "pass"]
            ):
                return invalid
            if steps[0][1] == "skipped":
                if len(steps) != 2:
                    return invalid
                if not allow_skipped:
                    return skipped_invalid
                continue
            if steps[0][1] != "pass" or len(steps) < 3:
                return invalid
            middle = steps[1:-1]
            if middle[-1][0] != "call" or any(step[0] != "subtest" for step in middle[:-1]):
                return invalid
            parent_failed = False
            parent_skipped = False
            for step_kind, outcome in middle:
                if outcome == "pass":
                    if step_kind == "subtest":
                        sub_passed += 1
                elif outcome == "skipped":
                    if not allow_skipped:
                        return skipped_invalid
                    if step_kind == "subtest":
                        sub_skipped += 1
                    else:
                        parent_skipped = True
                elif outcome == "assertion":
                    failures.add("assertion")
                    parent_failed = True
                    if step_kind == "subtest":
                        sub_failed += 1
                elif outcome in production:
                    failures.add("production")
                    parent_failed = True
                    if step_kind == "subtest":
                        sub_failed += 1
                elif outcome == "callfail":
                    # Completed call-phase exception raised from test code. Recorded, never
                    # credited by red-first; mutant classification decides whether it kills.
                    failures.add("callfail")
                    parent_failed = True
                    if step_kind == "subtest":
                        sub_failed += 1
                else:
                    return invalid
            if not parent_skipped:
                executed_cases.add(name)
                if not parent_failed:
                    passed_cases.add(name)
        if not executed_cases:
            return invalid
        if rc != int(bool(failures)):
            return invalid
        if "production" in failures:
            kind = "production"
        elif "assertion" in failures:
            kind = "assertion"
        elif failures:
            kind = "callfail"
        else:
            kind = "pass"
        subtests = SubtestCounts(sub_passed, sub_failed, sub_skipped)
        cases = frozenset(passed_cases) if kind == "pass" else frozenset(executed_cases)
        return CaseRun(proc.rc, proc.out, kind, cases, subtests=subtests)
    except (ValueError, TypeError, RecursionError):
        return invalid


def split_pytest_cmd(test_cmd: str) -> tuple[str, list[str]] | None:
    """(python executable, pytest flags) for 'python -m pytest ...' or 'pytest ...', else None."""
    args = shlex.split(test_cmd)
    if len(args) >= 3 and args[1:3] == ["-m", "pytest"] and _PYTHON.fullmatch(Path(args[0]).name):
        return args[0], args[3:]
    if args and Path(args[0]).name in ("pytest", "py.test"):
        return os.environ.get("MARK_SKEPTIC_PYTHON", DEFAULT_PYTHON), args[1:]
    return None


def observe(work, test_cmd, timeout, env=None, *, changed=(),
            allow_skipped: bool = False, allow_deselected: bool = False):
    """Keep subprocess diagnostics separate from a bounded, strict case record."""
    merged = {**(os.environ if env is None else env), "PYTHONDONTWRITEBYTECODE": "1"}
    try:
        split = split_pytest_cmd(test_cmd)
        if split is None:
            # Do not give an unsupported runner assertion or mutation credit.
            return CaseRun(127, "", "unsupported")
        exe, flags = split
        with tempfile.TemporaryFile() as file:
            fd = file.fileno()
            proc = run([exe, "-P", "-c", _OBSERVER, str(fd), *flags], cwd=work, timeout=timeout,
                       env=merged, pass_fds=(fd,))
            file.seek(0)
            return _classify(proc, file.read(_LIMIT + 1), changed,
                             allow_skipped=allow_skipped, allow_deselected=allow_deselected)
    except (ValueError, OSError):
        return CaseRun(127, "")
