"""Full test-suite gate on the patched scratch tree, with an optional baseline count."""
from __future__ import annotations

import os
import re
import shutil
from pathlib import Path

from mark_skeptic.models import GateResult
from mark_skeptic.proc import run

GATE_TIMEOUT = 900
PASSED_RE = re.compile(r"\b(\d+) passed\b")


def passed_count(output: str) -> int | None:
    """The 'N passed' figure from the last pytest-style summary line, if any."""
    found = PASSED_RE.findall(output)
    return int(found[-1]) if found else None


def run_gate(work: Path, gate_cmd: str, *, timeout: float = GATE_TIMEOUT,
             baseline_count: int | None = None, runner: str = "pytest") -> GateResult:
    """Run gate_cmd in the scratch tree. Output stays out of the report so verdicts are reproducible."""
    tmp = work.parent / "gate-tmp"
    tmp.mkdir(exist_ok=True)
    if runner == "java":
        from mark_skeptic import java_observer
        try:
            res = java_observer.observe(work, gate_cmd, timeout, env={"TMPDIR": str(tmp)})
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        if res.timed_out:
            return GateResult(True, False, 0, None, f"gate timed out after {timeout:.0f}s")
        if not res.ok:
            return GateResult(True, False, 0, None, f"gate failed (rc={res.rc}, outcome={res.outcome})")
        count = len(res.cases)
        if baseline_count is not None:
            dropped = max(0, baseline_count - count)
            if dropped:
                return GateResult(True, False, dropped, count,
                                  f"{count} passed, below the baseline of {baseline_count}")
            return GateResult(True, True, 0, count, f"{count} passed (baseline {baseline_count})")
        return GateResult(True, True, 0, count, f"gate passed ({count} passed)")

    shell = shutil.which("bash") or "sh"
    try:
        p = run([shell, "-c", gate_cmd], cwd=work, timeout=timeout,
                env={**os.environ, "TMPDIR": str(tmp), "PYTHONDONTWRITEBYTECODE": "1"})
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
