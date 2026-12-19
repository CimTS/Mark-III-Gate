"""Generic command observer: any test command, optionally gated by a build command.

The command runs through bash in the scratch tree. When build_cmd is given, it runs first;
if build_cmd fails or times out, observe() returns incomplete without running test_cmd so
compilation failures never earn red-first or mutant-kill credit.

Exit 0 is a pass. A clean non-zero exit (1..125, excluding 124) is a completed test failure
("assertion"). After a passing build_cmd, SIGABRT (134, e.g. C/C++ assert()) is classified as
"assertion", and fatal crash signals SIGILL/SIGBUS/SIGFPE/SIGSEGV (132, 135, 136, 139) are
classified as "callfail" (red-first stays fail-closed while crashing mutants are killed).
Timeouts, 124, 126, 127, 137 (SIGKILL), 143 (SIGTERM), and other signals stay "incomplete".
"""
from __future__ import annotations

import os
import shutil
import signal

from mark_skeptic.evidence import CaseRun
from mark_skeptic.proc import run

_CASE = frozenset({"generic-command"})
_ABORT_RCS = frozenset({134, -int(signal.SIGABRT)})
_CRASH_RCS = frozenset({
    132, 135, 136, 139,
    -int(signal.SIGILL), -int(signal.SIGBUS), -int(signal.SIGFPE), -int(signal.SIGSEGV),
})


def run_build(work, build_cmd: str, timeout: float, env=None) -> CaseRun | None:
    """Run build_cmd in work. Return None on success, or an incomplete CaseRun on failure/timeout."""
    shell = shutil.which("bash") or "sh"
    merged = {**os.environ, **env} if env else None
    proc = run([shell, "-c", build_cmd], cwd=work, timeout=timeout, env=merged)
    if proc.timed_out or proc.rc != 0:
        return CaseRun(proc.rc, proc.out, "incomplete")
    return None


def observe(work, test_cmd, timeout, env=None, *, changed=(),
            build_cmd: str | None = None, build_timeout: float | None = None):
    if not test_cmd or not test_cmd.strip():
        return CaseRun(127, "", "unsupported")
    built = False
    if build_cmd and build_cmd.strip():
        btimeout = timeout if build_timeout is None else build_timeout
        failed = run_build(work, build_cmd, btimeout, env)
        if failed is not None:
            return failed
        built = True
    shell = shutil.which("bash") or "sh"
    merged = {**os.environ, **env} if env else None
    proc = run([shell, "-c", test_cmd], cwd=work, timeout=timeout, env=merged)
    rc = proc.rc
    if proc.timed_out:
        return CaseRun(rc, proc.out, "incomplete", _CASE)
    if rc == 0:
        return CaseRun(rc, proc.out, "pass", _CASE)
    if 1 <= rc <= 125 and rc != 124:
        return CaseRun(rc, proc.out, "assertion", _CASE)
    if built:
        if rc in _ABORT_RCS:
            return CaseRun(rc, proc.out, "assertion", _CASE)
        if rc in _CRASH_RCS:
            return CaseRun(rc, proc.out, "callfail", _CASE)
    return CaseRun(rc, proc.out, "incomplete", _CASE)
