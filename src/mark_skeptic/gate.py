"""Full test-suite gate on the patched scratch tree, with an optional baseline count."""
from __future__ import annotations

import os
import re
import shlex
import shutil
import time
from collections.abc import Sequence
from pathlib import Path

from mark_skeptic.evidence import CaseRun
from mark_skeptic.generic_observer import run_build
from mark_skeptic.models import GateResult
from mark_skeptic.proc import run
from mark_skeptic.red_first import _reverted_error_hint
from mark_skeptic.sandbox import with_node_bin_path

GATE_TIMEOUT = 900
PASSED_RE = re.compile(r"(?<!subtests\s)\b(\d+) passed\b(?!\s+subtests\b)")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")
_HOST_PATH_RE = re.compile(r"/(?:home|Users|tmp|var/folders)/[^\s'\":,)\]]+")
_GDUNIT_FAIL_RE = re.compile(
    r"^\s*(?:res://)?([^\s>:]+\.gd)\s*(?:>|->)\s*([A-Za-z0-9_.\-/()]+)\s+\[?FAILED\]?\b"
)
_PYTEST_FAIL_RE = re.compile(r"^FAILED\s+(\S+)")
_GO_FAIL_RE = re.compile(r"^---\s+FAIL:\s+(\S+)")
_RUST_FAIL_RE = re.compile(r"^test\s+(\S+)\s+\.\.\.\s+FAILED\b")
_TAP_FAIL_RE = re.compile(r"^not ok\s+\d+\s*(?:-\s*)?(.+)$")
_SCENETREE_FAIL_RE = re.compile(
    r"^FAIL\s+((?:res://)?[^\s:]+\.gd:[A-Za-z0-9_.\-/()\[\]]+)\s*$"
)
_MAX_FAILED_NAMES = 3


def _gate_failure_summary(out: str, limit: int = 180) -> str:
    """Return up to 3 failed test names (or a sanitized error cause) from gate output."""
    if not out:
        return ""
    clean = _ANSI_RE.sub("", out)
    names: list[str] = []
    seen: set[str] = set()
    for raw in clean.splitlines():
        line = raw.strip()
        if not line:
            continue
        name = ""
        m = _GDUNIT_FAIL_RE.match(line)
        if m:
            name = f"{m.group(1)}::{m.group(2)}"
        else:
            for pat in (_PYTEST_FAIL_RE, _GO_FAIL_RE, _RUST_FAIL_RE, _TAP_FAIL_RE, _SCENETREE_FAIL_RE):
                pm = pat.match(line)
                if pm:
                    name = " ".join(pm.group(1).split())
                    break
        if name and name not in seen:
            seen.add(name)
            names.append(name)
    if names:
        extra = len(names) - _MAX_FAILED_NAMES
        summary = ", ".join(names[:_MAX_FAILED_NAMES])
        if extra > 0:
            summary = f"{summary} (+{extra} more)"
    else:
        summary = _reverted_error_hint(clean, limit=limit)
    if not summary:
        return ""
    summary = _HOST_PATH_RE.sub("<path>", summary)
    if len(summary) > limit:
        return summary[: limit - 3] + "..."
    return summary


# pytest options that take a separate value, so the next argument is that value and
# never an option of its own (e.g. "-k -n" selects tests whose name matches "-n").
_PYTEST_VALUE_OPTS = frozenset({
    "-k", "-m", "-p", "-c", "-o", "-W", "-r",
    "--override-ini", "--pythonwarnings", "--config-file",
    "--tb", "--capture", "--maxfail", "--durations", "--durations-min", "--verbosity",
    "--color", "--junitxml", "--junit-xml", "--junit-prefix", "--junitprefix",
    "--ignore", "--ignore-glob", "--deselect", "--basetemp", "--rootdir", "--confcutdir",
    "--import-mode", "--doctest-glob", "--show-capture",
    "--log-level", "--log-format", "--log-date-format", "--log-cli-level",
    "--log-cli-format", "--log-cli-date-format", "--log-file", "--log-file-level",
    "--log-file-format", "--log-file-date-format", "--log-file-mode", "--log-disable",
})
_SHORT_VALUE_OPTS = ("-k", "-m", "-p", "-c", "-o", "-W", "-r")
# -n, -n2, -n=2, -nauto, -nlogical, -n=logical; never --noconftest or --no-header.
_XDIST_N_RE = re.compile(r"-n(?:=?(?:[0-9]+|auto|logical))?")


def _xdist_flag(arg: str) -> bool:
    if _XDIST_N_RE.fullmatch(arg):
        return True
    return arg in ("--numprocesses", "--dist") or arg.startswith(("--numprocesses=", "--dist="))


def _addopts_have_xdist(value: str) -> bool:
    try:
        extra = shlex.split(value)
    except ValueError:
        extra = value.split()
    return _has_pytest_xdist_flags(extra)


def _ini_override_has_xdist(ini: str) -> bool:
    return ini.startswith("addopts=") and _addopts_have_xdist(ini[len("addopts="):])


def _has_pytest_xdist_flags(flags: Sequence[str]) -> bool:
    """True when pytest flags enable pytest-xdist distribution (-n, --numprocesses, --dist).

    The value of another option is never read as a flag, and neither are positional
    arguments after a "--" separator. xdist options injected through
    -o/--override-ini addopts=... count as well.
    """
    i = 0
    n = len(flags)
    while i < n:
        arg = flags[i]
        if arg == "--":
            return False
        if arg in ("-o", "--override-ini"):
            if i + 1 < n and _ini_override_has_xdist(flags[i + 1]):
                return True
            i += 2
            continue
        if arg.startswith("--override-ini="):
            if _ini_override_has_xdist(arg[len("--override-ini="):]):
                return True
            i += 1
            continue
        if arg in _PYTEST_VALUE_OPTS:
            i += 2
            continue
        if _xdist_flag(arg):
            return True
        if not arg.startswith("--") and len(arg) > 2 and arg[:2] in _SHORT_VALUE_OPTS:
            attached = arg[2:]
            if arg[:2] == "-o" and _ini_override_has_xdist(attached.removeprefix("=")):
                return True
        i += 1
    return False


def passed_count(output: str) -> int | None:
    """The 'N passed' figure from the last pytest-style summary line, if any."""
    found = PASSED_RE.findall(output)
    return int(found[-1]) if found else None


def _structured_result(res: CaseRun, timeout: float, baseline_count: int | None, *,
                       count: int | None = None) -> GateResult:
    if res.timed_out:
        return GateResult(True, False, 0, None, f"gate timed out after {timeout:.0f}s")
    if not res.ok:
        base = f"gate failed (rc={res.rc}, outcome={res.outcome})"
        hint = res.detail or _gate_failure_summary(res.out)
        detail = f"{base}; failed: {hint}" if hint else base
        return GateResult(True, False, 0, None, detail)
    n = len(res.cases) if count is None else count
    sub_passed = res.subtests.passed
    sub_note = f", {sub_passed} subtests passed" if sub_passed else ""
    if baseline_count is not None:
        dropped = max(0, baseline_count - n)
        if dropped:
            suffix = f" ({sub_passed} subtests passed)" if sub_passed else ""
            return GateResult(True, False, dropped, n,
                              f"{n} passed, below the baseline of {baseline_count}{suffix}")
        return GateResult(True, True, 0, n, f"{n} passed (baseline {baseline_count}{sub_note})")
    return GateResult(True, True, 0, n, f"gate passed ({n} passed{sub_note})")


def _shell_chain(cmd: str) -> list[str] | None:
    from mark_skeptic import node_observer
    return node_observer.split_shell_chain(cmd)


def _starts_with(cmd: str, names: tuple[str, ...]) -> bool:
    try:
        args = shlex.split(cmd)
    except ValueError:
        return False
    return bool(args) and Path(args[0]).name in names


def _unsupported_shell(detail: str = "gate command uses shell operators other than '&&'") -> GateResult:
    return GateResult(True, False, 0, None, detail)


def _run_trailing(work: Path, segments: list[str], deadline: float, env: dict[str, str],
                  result: GateResult) -> GateResult:
    """Run the checks chained with '&&' after a structured test run; every one must exit 0."""
    shell = shutil.which("bash") or "sh"
    for seg in segments:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return GateResult(True, False, 0, None, "gate timed out before a chained check ran")
        p = run([shell, "-c", seg], cwd=work, timeout=remaining, env=env)
        if p.timed_out:
            return GateResult(True, False, 0, None, "gate timed out during a chained check")
        if not p.ok:
            base = f"gate failed (rc={p.rc}): a check chained after the tests with '&&' failed"
            hint = _gate_failure_summary(p.out)
            return GateResult(True, False, 0, None, f"{base}; failed: {hint}" if hint else base)
    return result


def _structured_gate(work: Path, first: str, rest: list[str], timeout: float, baseline_count: int | None,
                     env: dict[str, str], observe_first) -> GateResult:
    deadline = time.monotonic() + timeout
    res, count = observe_first(first)
    result = _structured_result(res, timeout, baseline_count, count=count)
    if not result.passed or not rest:
        return result
    return _run_trailing(work, rest, deadline, env, result)


def run_gate(work: Path, gate_cmd: str, *, timeout: float = GATE_TIMEOUT,
             baseline_count: int | None = None, runner: str = "pytest",
             build_cmd: str | None = None, build_timeout: float | None = None,
             junit_dir: str | None = None, nunit_xml: str | None = None,
             engine_dir: str | None = None) -> GateResult:
    """Run gate_cmd in the scratch tree. Output stays out of the report so verdicts are reproducible."""
    tmp = work.parent / "gate-tmp"
    tmp.mkdir(exist_ok=True)
    base_env = with_node_bin_path(work, {**os.environ, "TMPDIR": str(tmp), "PYTHONDONTWRITEBYTECODE": "1"})
    try:
        if runner == "unreal":
            from mark_skeptic import unreal_observer
            res = unreal_observer.observe(work, gate_cmd, timeout, env=base_env,
                                          build_cmd=build_cmd, build_timeout=build_timeout,
                                          engine_dir=engine_dir)
            return _structured_result(res, timeout, baseline_count)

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
            chain = _shell_chain(gate_cmd)
            if chain is None:
                if _starts_with(gate_cmd, ("godot", "godot4", "gdtest.sh", "run_gd_tests.sh", "runtest.sh")):
                    return _unsupported_shell()
            else:
                first, rest = chain[0], chain[1:]
                if rest:
                    def observe_godot(cmd: str):
                        return godot_observer.observe(work, cmd, timeout, env=base_env, junit_dir=junit_dir), None
                    return _structured_gate(work, first, rest, timeout, baseline_count, base_env, observe_godot)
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

        if runner == "ctest":
            from mark_skeptic import ctest_observer
            res = ctest_observer.observe(work, gate_cmd, timeout, env=base_env)
            return _structured_result(res, timeout, baseline_count)

        if runner == "tap":
            from mark_skeptic import tap_observer
            res = tap_observer.observe(work, gate_cmd, timeout, env=base_env)
            return _structured_result(res, timeout, baseline_count)

        if runner == "node":
            from mark_skeptic import node_observer
            chain = _shell_chain(gate_cmd)
            if chain is None:
                # '||', ';', '|' or '&' would be literal node arguments without a shell, and a
                # shell could let a later command mask failing tests ('|| true', '; true').
                if _starts_with(gate_cmd, ("node", "nodejs")):
                    return _unsupported_shell()
            else:
                first, rest = chain[0], chain[1:]
                if node_observer.split_node_cmd(first) is not None:
                    def observe_node(cmd: str):
                        res = node_observer.observe(work, cmd, timeout, env=base_env)
                        parsed = node_observer.parse_tap(res.out) if res.ok else None
                        return res, parsed[1]["pass"] if parsed is not None else len(res.cases)
                    return _structured_gate(work, first, rest, timeout, baseline_count, base_env, observe_node)
                if rest and any(node_observer.split_node_cmd(seg) is not None for seg in rest):
                    return _unsupported_shell("gate command chains '&&' before the node test command")

        if runner == "pytest":
            from mark_skeptic import evidence
            split = evidence.split_pytest_cmd(gate_cmd)
            chain = _shell_chain(gate_cmd)
            first = chain[0] if chain else gate_cmd
            if chain is not None and len(chain) > 1:
                split = evidence.split_pytest_cmd(first)
            # The pytest observer cannot collect results from pytest-xdist workers, so
            # xdist gates use the shell path and its "N passed" summary instead.
            if split is not None and not _has_pytest_xdist_flags(split[1]):
                if chain is None:
                    return _unsupported_shell()
                rest = chain[1:]

                def observe_pytest(cmd: str):
                    return evidence.observe(work, cmd, timeout, env=base_env,
                                            allow_skipped=True, allow_deselected=True), None
                return _structured_gate(work, first, rest, timeout, baseline_count, base_env, observe_pytest)
            if chain is None and split is not None:
                return _unsupported_shell()

        shell = shutil.which("bash") or "sh"
        p = run([shell, "-c", gate_cmd], cwd=work, timeout=timeout, env=base_env)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    count = passed_count(p.out)
    if p.timed_out:
        return GateResult(True, False, 0, count, f"gate timed out after {timeout:.0f}s")
    if not p.ok:
        base = f"gate failed (rc={p.rc})"
        hint = _gate_failure_summary(p.out)
        detail = f"{base}; failed: {hint}" if hint else base
        return GateResult(True, False, 0, count, detail)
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
