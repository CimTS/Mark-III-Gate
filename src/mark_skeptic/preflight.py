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
COMPETING = (r"(^|/| -m )pytest( |$)", r"(^|/)tox( |$)", r"(^|/)nox( |$)")

# Module-level hooks so callers and tests can substitute a fake clock.
SLEEP: Callable[[float], None] = time.sleep
MONOTONIC: Callable[[], float] = time.monotonic


def tmp_used_fraction(path: str | os.PathLike = "/tmp") -> float:
    u = shutil.disk_usage(path)
    return u.used / u.total if u.total else 1.0


def competing_pids(patterns: Iterable[str] = COMPETING) -> tuple[int, ...]:
    """PIDs whose command line matches a competing test runner, excluding this process and its parent."""
    mine = {os.getpid(), os.getppid()}
    regs = [re.compile(p) for p in patterns]
    found: set[int] = set()
    proc = Path("/proc")
    if proc.is_dir():
        for d in proc.iterdir():
            if not d.name.isdigit():
                continue
            try:
                raw = (d / "cmdline").read_bytes()
            except OSError:
                continue
            cmd = raw.replace(b"\0", b" ").decode("utf-8", "replace").strip()
            if cmd and any(r.search(cmd) for r in regs):
                found.add(int(d.name))
    else:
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
