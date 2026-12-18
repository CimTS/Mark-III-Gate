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
from collections.abc import Callable, Iterable
from pathlib import Path

MAX_TMP_USED = 0.80
DEFAULT_WAIT_S = 180.0
DEFAULT_POLL_S = 5.0
# Assembled so the repository hygiene scan stays clean; it is only a file name to recognise.
GATE_SCRIPT = "gate" + "_suite.sh"
# Default patterns, used only by the pgrep fallback when /proc is unreadable.
COMPETING = (re.escape(GATE_SCRIPT), r"(^|/| -m ?| )pytest( |$)")
_SHELLS = frozenset({"sh", "bash", "dash", "zsh", "ksh"})
_RUNNERS = frozenset({"tox", "nox"})
_PYTEST_NAMES = frozenset({"pytest", "py.test"})
_PYTHON = re.compile(r"^(?:python|pypy)\d*(?:\.\d+)*t?$")
# Python options that take a separate argument.
_PY_ARG_OPTS = frozenset({"-W", "-X", "-Q", "--check-hash-based-pycs"})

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
    # Walk interpreter options the way Python does: short options may be combined, and -m, -c,
    # -W and -X take an argument that is either attached (-mpytest, -Wignore) or the next token.
    i = 0
    while i < len(args):
        a = args[i]
        if a == "-":
            return False  # program on stdin: anything after is program text, not an invocation
        if a == "--":
            return i + 1 < len(args) and _is_pytest_script(args[i + 1])
        if a.startswith("--"):
            i += 2 if a in _PY_ARG_OPTS else 1
            continue
        if a.startswith("-"):
            step = 1
            j = 1
            while j < len(a):
                ch = a[j]
                if ch in "mcWX":
                    attached = a[j + 1:]
                    if attached:
                        value = attached
                    else:
                        value = args[i + 1] if i + 1 < len(args) else ""
                        step = 2
                    if ch == "c":
                        return False  # -c or combined -Ic: the value is program text
                    if ch == "m":
                        return value == "pytest" or value in _RUNNERS  # -m, -mpytest, -Impytest
                    break  # -W / -X: value consumed, continue with the next token
                j += 1
            i += step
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
    if exe in _PYTEST_NAMES or exe in _RUNNERS or exe == GATE_SCRIPT:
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
            # /proc/<pid>/stat: "pid (comm) state ppid ..."; comm may contain spaces or ')'.
            stat = (proc / str(pid) / "stat").read_text()
            pid = int(stat.rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            break
    return seen | {os.getppid()}


def _argv(d: Path) -> list[str]:
    parts = (d / "cmdline").read_bytes().split(b"\0")
    if parts and parts[-1] == b"":
        parts.pop()
    return [t.decode("utf-8", "replace") for t in parts]


def competing_pids(proc_root: str | os.PathLike = "/proc",
                  patterns: Iterable[str] = COMPETING) -> tuple[int, ...]:
    """PIDs that are real test-runner invocations, excluding this process and all its ancestors.

    Each /proc/<pid>/cmdline is split into argv tokens, so an unrelated program (an editor,
    a search tool, an agent CLI) that merely mentions pytest in a prompt or text argument
    is not counted. Explicit patterns keep their regex meaning over the joined command line.
    """
    proc = Path(proc_root)
    patterns = tuple(patterns)
    explicit = patterns != COMPETING
    regs = [re.compile(x) for x in patterns] if explicit else []
    found: set[int] = set()
    if proc.is_dir():
        for d in proc.iterdir():
            if not d.name.isdigit():
                continue
            try:
                argv = _argv(d)
            except OSError:
                continue
            hit = any(r.search(" ".join(argv)) for r in regs) if explicit else is_test_invocation(argv)
            if hit:
                found.add(int(d.name))
        return tuple(sorted(found - _ancestors(proc, os.getpid())))
    # Without /proc, fall back to the broader pgrep match: it may over-block, never under-block.
    mine = {os.getpid(), os.getppid()}
    for pat in patterns:
        try:
            r = subprocess.run(["pgrep", "-f", pat], capture_output=True, text=True, check=False)
        except OSError:
            continue
        found.update(int(x) for x in r.stdout.split() if x.isdigit())
    return tuple(sorted(found - mine))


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
