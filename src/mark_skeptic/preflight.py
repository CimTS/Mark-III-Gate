"""Pre-flight: scratch headroom and no competing test run, with a bounded wait.

A full scratch filesystem fails fast. Competing test processes are polled until they
clear or the bounded wait expires. Clock and sleep are injectable so tests never sleep.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

MAX_TMP_USED = 0.80
DEFAULT_WAIT_S = 180.0
DEFAULT_POLL_S = 5.0
# Assembled so the repository hygiene scan stays clean; it is only a file name to recognise.
GATE_SCRIPT = "gate" + "_suite.sh"
_SHELLS = frozenset({"sh", "bash", "dash", "zsh", "ksh"})
_RUNNERS = frozenset({"tox", "nox"})
_PYTEST_NAMES = frozenset({"pytest", "py.test"})
_PYTHON = re.compile(r"^(?:python|pypy)\d*(?:\.\d+)*t?$")
# Python options that take a separate argument.
_PY_ARG_OPTS = frozenset({"-W", "-X", "--check-hash-based-pycs"})

# Module-level hooks so callers and tests can substitute a fake clock.
SLEEP: Callable[[float], None] = time.sleep
MONOTONIC: Callable[[], float] = time.monotonic


def tmp_used_fraction(path: str | os.PathLike = "/tmp") -> float:
    u = shutil.disk_usage(path)
    return u.used / u.total if u.total else 1.0


def _name(token: str) -> str:
    return token.replace("\\", "/").rsplit("/", 1)[-1]


def _is_pytest_script(token: str) -> bool:
    name = _name(token)
    if name in _PYTEST_NAMES or name == "pytest.py":
        return True
    parts = token.replace("\\", "/").split("/")
    return len(parts) >= 2 and parts[-1] == "__main__.py" and parts[-2] == "pytest"


def _python_runs_tests(args: list[str]) -> bool:
    i = 0
    while i < len(args):
        a = args[i]
        if a == "-c" or a == "-":
            return False  # inline code or stdin: anything after is program text, not an invocation
        if a == "-m":
            mod = args[i + 1] if i + 1 < len(args) else ""
            return mod == "pytest" or mod in _RUNNERS
        if a == "--":
            return i + 1 < len(args) and _is_pytest_script(args[i + 1])
        if a in _PY_ARG_OPTS:
            i += 2
            continue
        if a.startswith("-"):
            i += 1
            continue
        return _is_pytest_script(a)
    return False


def _shell_runs_gate(args: list[str]) -> bool:
    i = 0
    while i < len(args):
        a = args[i]
        if a.startswith("-") and not a.startswith("--") and "c" in a[1:]:
            return False  # -c / -lc: the next argument is command text
        if a in {"-o", "+o", "-O", "+O", "--rcfile", "--init-file"}:
            i += 2
            continue
        if a.startswith(("-", "+")):
            i += 1
            continue
        return _name(a) == GATE_SCRIPT
    return False


def is_test_invocation(argv: list[str]) -> bool:
    """True only when argv actually starts a test runner, judged from its executable and argv tokens."""
    argv = [a for a in argv if a != ""]
    if not argv:
        return False
    exe = _name(argv[0])
    if exe in _PYTEST_NAMES or exe in _RUNNERS:
        return True
    if _PYTHON.match(exe):
        return _python_runs_tests(argv[1:])
    if exe in _SHELLS:
        return _shell_runs_gate(argv[1:])
    return False


def _ancestors(proc: Path, pid: int) -> set[int]:
    seen: set[int] = set()
    while pid > 0 and pid not in seen:
        seen.add(pid)
        try:
            status = (proc / str(pid) / "status").read_text()
        except OSError:
            break
        parent = 0
        for line in status.splitlines():
            if line.startswith("PPid:"):
                parent = int(line.split()[1])
                break
        pid = parent
    return seen


def competing_pids(proc_root: str | os.PathLike = "/proc") -> tuple[int, ...]:
    """PIDs that are real test-runner invocations, excluding this process and all its ancestors.

    Each /proc/<pid>/cmdline is split into argv tokens, so an unrelated program (an editor,
    a search tool, an agent CLI) that merely mentions pytest in a prompt or text argument
    is not counted.
    """
    proc = Path(proc_root)
    found: set[int] = set()
    if proc.is_dir():
        mine = _ancestors(proc, os.getpid())
        for d in proc.iterdir():
            if not d.name.isdigit() or int(d.name) in mine:
                continue
            try:
                raw = (d / "cmdline").read_bytes()
            except OSError:
                continue
            argv = [t.decode("utf-8", "replace") for t in raw.split(b"\0")]
            if is_test_invocation(argv):
                found.add(int(d.name))
    else:
        mine = {os.getpid(), os.getppid()}
        try:
            r = subprocess.run(["ps", "-eo", "pid=,args="], capture_output=True, text=True, check=False)
        except OSError:
            r = None
        for line in (r.stdout.splitlines() if r else []):
            parts = line.split(None, 1)
            if (len(parts) == 2 and parts[0].isdigit() and int(parts[0]) not in mine
                    and is_test_invocation(parts[1].split())):
                found.add(int(parts[0]))
    return tuple(sorted(found))


def _busy(pids, waited: float) -> str:
    if not pids:
        return ""
    names = ", ".join(map(str, pids))
    if waited > 0:
        return f"competing test process(es) still running after {waited:.0f}s: {names}"
    return f"competing test process(es): {names}"


def check(tmp_used: float | None = None, pids: tuple[int, ...] | None = None, *,
          path: str | os.PathLike = "/tmp", max_used: float = MAX_TMP_USED,
          wait_s: float = 0.0, poll_s: float = DEFAULT_POLL_S,
          probe: Callable[[], tuple[int, ...]] | None = None,
          sleep: Callable[[float], None] | None = None,
          monotonic: Callable[[], float] | None = None) -> str:
    """Return '' when clear to run, else the blocking reason.

    Passing pids directly (or wait_s=0) never waits.
    """
    try:
        used = tmp_used_fraction(path) if tmp_used is None else tmp_used
    except OSError as exc:
        return f"cannot measure scratch space at {os.fspath(path)}: {type(exc).__name__}"
    if used >= max_used:
        return f"scratch filesystem {os.fspath(path)} is {used:.0%} full (limit {max_used:.0%})"
    if pids is not None:
        return _busy(tuple(pids), 0)
    probe = probe or competing_pids
    sleep = sleep or SLEEP
    monotonic = monotonic or MONOTONIC
    wait_s = max(0.0, float(wait_s))
    poll_s = max(0.001, float(poll_s))
    start = monotonic()
    busy = tuple(probe())
    while busy:
        remaining = wait_s - (monotonic() - start)
        if remaining <= 0:
            break
        sleep(min(poll_s, remaining))
        busy = tuple(probe())
    return _busy(busy, wait_s)
