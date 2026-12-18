"""Generic command observer: any test command, judged only by its exit status.

The command runs through bash in the scratch tree. Exit 0 is a pass. A clean non-zero exit
(1..125) is a completed test failure ("assertion"): unlike pytest and node, a generic command
cannot show *why* it failed, so red-first accepts it only when the patched run passed. Timeouts,
124, 126/127 (not executable / not found), other codes and signals are infrastructure errors.
"""
from __future__ import annotations

import os
import shutil

from mark_skeptic.evidence import CaseRun
from mark_skeptic.proc import run

_CASE = frozenset({"generic-command"})


def observe(work, test_cmd, timeout, env=None, *, changed=()):
    if not test_cmd or not test_cmd.strip():
        return CaseRun(127, "", "unsupported")
    shell = shutil.which("bash") or "sh"
    merged = {**os.environ, **env} if env else None
    proc = run([shell, "-c", test_cmd], cwd=work, timeout=timeout, env=merged)
    rc = proc.rc
    if rc == 0:
        return CaseRun(rc, proc.out, "pass", _CASE)
    if 1 <= rc <= 125 and rc != 124:
        return CaseRun(rc, proc.out, "assertion", _CASE)
    return CaseRun(rc, proc.out, "incomplete", _CASE)
