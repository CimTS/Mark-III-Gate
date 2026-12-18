"""A successful process and a completed test run are different facts.

observe() runs pytest through pytest_observer in a child process and accepts only a strict,
bounded case record: every case must have passed setup and teardown, and every failing call
must be a verified assertion or an exception raised from a named production file.
A completed call-phase exception raised from test code is recorded as "callfail" (never as
red-first evidence) so mutant runs can tell it apart from setup, collection or import trouble.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import tempfile
from dataclasses import dataclass
from pathlib import Path

from mark_skeptic.proc import Proc, run

_OBSERVER = Path(__file__).with_name("pytest_observer.py").read_text()
_LIMIT = 4 * 1024 * 1024
_PYTHON = re.compile(r"python(\d+(\.\d+)?)?(\.exe)?")
DEFAULT_PYTHON = "python3"


@dataclass(frozen=True)
class CaseRun(Proc):
    outcome: str = "incomplete"  # pass | assertion | production | callfail | incomplete | unsupported
    cases: frozenset[str] = frozenset()

    @property
    def ok(self):
        return self.rc == 0 and self.outcome == "pass" and bool(self.cases)


def _classify(proc, raw, changed):
    invalid = CaseRun(proc.rc, proc.out)
    if not raw or len(raw) > _LIMIT or proc.rc not in (0, 1):
        return invalid
    try:
        rc, problems, rows = json.loads(raw)
        if (
            type(rc) is not int
            or rc != proc.rc
            or problems != []
            or not rows
            or not isinstance(rows, dict)
        ):
            return invalid
        production = {hashlib.sha256(path.encode()).hexdigest() for path in changed}
        failures = set()
        for name, steps in rows.items():
            if (
                not re.fullmatch("[a-f0-9]{64}", name)
                or not isinstance(steps, list)
                or len(steps) != 3
                or steps[0] != ["setup", "pass"]
                or steps[2] != ["teardown", "pass"]
                or not isinstance(steps[1], list)
                or len(steps[1]) != 2
                or steps[1][0] != "call"
            ):
                return invalid
            outcome = steps[1][1]
            if outcome == "assertion":
                failures.add("assertion")
            elif outcome in production:
                failures.add("production")
            elif outcome == "callfail":
                # Completed call-phase exception raised from test code. Recorded, never
                # credited by red-first; mutant classification decides whether it kills.
                failures.add("callfail")
            elif outcome != "pass":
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
        return CaseRun(proc.rc, proc.out, kind, frozenset(rows))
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


def observe(work, test_cmd, timeout, env=None, *, changed=()):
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
            return _classify(proc, file.read(_LIMIT + 1), changed)
    except (ValueError, OSError):
        return CaseRun(127, "")
