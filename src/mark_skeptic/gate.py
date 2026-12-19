"""Full test-suite gate on the patched scratch tree, with an optional baseline count."""
from __future__ import annotations

import os
import re
import shutil
from pathlib import Path

from mark_skeptic.evidence import CaseRun
from mark_skeptic.generic_observer import run_build
from mark_skeptic.models import GateResult
from mark_skeptic.proc import run

GATE_TIMEOUT = 900
PASSED_RE = re.compile(r"\b(\d+) passed\b")


def passed_count(output: str) -> int | None:
    """The 'N passed' figure from the last pytest-style summary line, if any."""
    found = PASSED_RE.findall(output)
    return int(found[-1]) if found else None


def _structured_result(res: CaseRun, timeout: float, baseline_count: int | None, *,
                       count: int | None = None) -> GateResult:
    if res.timed_out:
        return GateResult(True, False, 0, None, f"gate timed out after {timeout:.0f}s")
    if not res.ok:
        return GateResult(True, False, 0, None, f"gate failed (rc={res.rc}, outcome={res.outcome})")
    n = len(res.cases) if count is None else count
    if baseline_count is not None:
        dropped = max(0, baseline_count - n)
        if dropped:
            return GateResult(True, False, dropped, n,
                              f"{n} passed, below the baseline of {baseline_count}")
        return GateResult(True, True, 0, n, f"{n} passed (baseline {baseline_count})")
    return GateResult(True, True, 0, n, f"gate passed ({n} passed)")


def run_gate(work: Path, gate_cmd: str, *, timeout: float = GATE_TIMEOUT,
             baseline_count: int | None = None, runner: str = "pytest",
             build_cmd: str | None = None, build_timeout: float | None = None,
             junit_dir: str | None = None, nunit_xml: str | None = None) -> GateResult:
    """Run gate_cmd in the scratch tree. Output stays out of the report so verdicts are reproducible."""
    tmp = work.parent / "gate-tmp"
    tmp.mkdir(exist_ok=True)
    base_env = {**os.environ, "TMPDIR": str(tmp), "PYTHONDONTWRITEBYTECODE": "1"}
    try:
        if build_cmd and build_cmd.strip():
            btimeout = timeout if build_timeout is None else build_timeout
            build_failed = run_build(work, build_cmd, btimeout, env=base_env)
            if build_failed is not None:
                if build_failed.timed_out:
                    return GateResult(True, False, 0, None, f"gate build timed out after {btimeout:.0f}s")
                return GateResult(True, False, 0, None, f"gate build failed (rc={build_failed.rc})")

        if runner == "java":
            from mark_skeptic import java_observer
            report_dirs = (junit_dir,) if junit_dir else ()
            res = java_observer.observe(work, gate_cmd, timeout, env=base_env, report_dirs=report_dirs)
            return _structured_result(res, timeout, baseline_count)

        if runner == "godot":
            from mark_skeptic import godot_observer
            res = godot_observer.observe(work, gate_cmd, timeout, env=base_env, junit_dir=junit_dir)
            return _structured_result(res, timeout, baseline_count)

        if runner == "unity":
            from mark_skeptic import unity_observer
            res = unity_observer.observe(work, gate_cmd, timeout, env=base_env,
                                         nunit_xml=nunit_xml, junit_dir=junit_dir)
            return _structured_result(res, timeout, baseline_count)

        if runner == "junit":
            from mark_skeptic import junit_observer
            res = junit_observer.observe(work, gate_cmd, timeout, env=base_env, junit_dir=junit_dir)
            return _structured_result(res, timeout, baseline_count)

        if runner == "tap":
            from mark_skeptic import tap_observer
            res = tap_observer.observe(work, gate_cmd, timeout, env=base_env)
            return _structured_result(res, timeout, baseline_count)

        if runner == "node":
            from mark_skeptic import node_observer
            if node_observer.split_node_cmd(gate_cmd) is not None:
                res = node_observer.observe(work, gate_cmd, timeout, env=base_env)
                parsed = node_observer.parse_tap(res.out) if res.ok else None
                node_count = parsed[1]["pass"] if parsed is not None else len(res.cases)
                return _structured_result(res, timeout, baseline_count, count=node_count)

        shell = shutil.which("bash") or "sh"
        p = run([shell, "-c", gate_cmd], cwd=work, timeout=timeout, env=base_env)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    count = passed_count(p.out)
    if p.timed_out:
        return GateResult(True, False, 0, count, f"gate timed out after {timeout:.0f}s")
    if not p.ok:
        return GateResult(True, False, 0, count, f"gate failed (rc={p.rc})")
    if baseline_count is not None:
        if count is None:
            return GateResult(True, False, 0, None,
                              "gate passed but printed no 'N passed' summary to compare with the baseline")
        dropped = max(0, baseline_count - count)
        if dropped:
            return GateResult(True, False, dropped, count,
                              f"{count} passed, below the baseline of {baseline_count}")
        return GateResult(True, True, 0, count, f"{count} passed (baseline {baseline_count})")
    return GateResult(True, True, 0, count, "gate passed" + (f" ({count} passed)" if count is not None else ""))
