"""Strict TAP v13/v14 observer for --runner tap (bats, prove, C/C++ TAP, meson, etc.).

Only a well-formed TAP stream with an explicit plan 1..N (N > 0), strictly monotonic test
points 1..N, no 'Bail out!', at least one executed (non-SKIP/non-TODO) test, and exit status
agreeing with the failing points is credited. Malformed output, missing/mismatched plans,
truncated YAML blocks, all-skipped runs, timeouts, and signals fail closed as "incomplete".
"""
from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass

from mark_skeptic.evidence import CaseRun
from mark_skeptic.generic_observer import run_build
from mark_skeptic.proc import run

_LIMIT = 4 * 1024 * 1024
_VERSION = re.compile(r"^TAP version (?P<ver>\d+)\s*$", re.IGNORECASE)
_BAILOUT = re.compile(r"^\s*bail out!(?:\s|$)", re.IGNORECASE)
_PLAN = re.compile(r"^(?P<indent> *)1\.\.(?P<n>\d+)(?:\s*#.*)?\s*$")
_POINT = re.compile(r"^(?P<indent> *)(?P<ok>not ok|ok)\s+(?P<num>\d+)(?:\s+(?P<rest>.*))?$")
_DIRECTIVE = re.compile(r"(?:^|\s+)(?<!\\)#\s*(?P<dir>SKIP|TODO)\b.*$", re.IGNORECASE)


@dataclass(frozen=True)
class _TapPoint:
    num: int
    ok: bool
    desc: str
    directive: str


def _parse_desc_directive(rest: str) -> tuple[str, str]:
    text = rest.strip()
    directive = ""
    m = _DIRECTIVE.search(text)
    if m:
        directive = m["dir"].upper()
        text = text[: m.start()].strip()
    if text.startswith("-"):
        text = text[1:].strip()
    return text, directive


def parse_tap(text: str) -> list[_TapPoint] | None:
    """Parse a strict TAP v13/v14 stream and return top-level points, or None if malformed."""
    lines = text.split("\n")
    idx = 0
    while idx < len(lines) and not lines[idx].strip():
        idx += 1
    if idx >= len(lines):
        return None

    first = lines[idx].rstrip("\r")
    vm = _VERSION.match(first)
    if vm:
        if vm["ver"] not in ("13", "14"):
            return None
        idx += 1

    points: list[_TapPoint] = []
    top_plan: int | None = None
    trailing_plan = False
    sub_counters: dict[int, int] = {}

    while idx < len(lines):
        line = lines[idx].rstrip("\r")
        idx += 1
        stripped = line.strip()
        if not stripped:
            continue
        if _BAILOUT.match(line):
            return None
        if _VERSION.match(line):
            return None
        if stripped.startswith("#"):
            continue

        pm = _PLAN.match(line)
        if pm:
            indent = len(pm["indent"])
            n = int(pm["n"])
            if indent == 0:
                if top_plan is not None or n <= 0:
                    return None
                top_plan = n
                if points:
                    trailing_plan = True
            elif n < 0:
                return None
            continue

        pt = _POINT.match(line)
        if not pt:
            return None

        indent = len(pt["indent"])
        num = int(pt["num"])
        is_ok = pt["ok"] == "ok"
        desc, directive = _parse_desc_directive(pt["rest"] or "")

        if indent == 0:
            if trailing_plan:
                return None
            # Leaving any nested subtest scope resets deeper subtest counters.
            sub_counters.clear()
            expected = len(points) + 1
            if num != expected:
                return None
            points.append(_TapPoint(num, is_ok, desc, directive))
        else:
            # Drop counters deeper than current indent when returning outward.
            for k in [k for k in sub_counters if k > indent]:
                del sub_counters[k]
            expected = sub_counters.get(indent, 0) + 1
            if num != expected:
                return None
            sub_counters[indent] = num

        # Optional YAML diagnostic block attached to this test point.
        j = idx
        while j < len(lines) and not lines[j].strip():
            j += 1
        if j < len(lines):
            probe = lines[j].rstrip("\r")
            probe_indent = len(probe) - len(probe.lstrip(" "))
            if probe.strip() == "---" and probe_indent > indent:
                j += 1
                while j < len(lines):
                    yline = lines[j].rstrip("\r")
                    if yline.strip() == "..." and (len(yline) - len(yline.lstrip(" "))) == probe_indent:
                        break
                    j += 1
                if j >= len(lines):
                    return None
                idx = j + 1

    if top_plan is None or top_plan <= 0 or len(points) != top_plan:
        return None
    return points


def classify_tap(rc: int, text: str, *, timed_out: bool = False) -> CaseRun:
    """Strictly classify a TAP v13/v14 process result into a CaseRun."""
    invalid = CaseRun(rc, text, "incomplete")
    if timed_out or rc < 0 or rc in (124, 126, 127) or rc > 125:
        return invalid
    if not text or len(text) > _LIMIT:
        return invalid
    points = parse_tap(text)
    if points is None:
        return invalid

    passed = failed = 0
    executed_cases: set[str] = set()
    occurrences: dict[str, int] = {}
    for p in points:
        if p.directive in ("SKIP", "TODO"):
            continue
        label = p.desc or f"test-{p.num}"
        occurrences[label] = occurrences.get(label, 0) + 1
        case_id = f"{label}#{occurrences[label]}" if occurrences[label] > 1 else label
        executed_cases.add(case_id)
        if p.ok:
            passed += 1
        else:
            failed += 1

    if passed == 0 and failed == 0:
        return invalid
    if rc == 0:
        if failed == 0 and passed > 0:
            return CaseRun(0, text, "pass", frozenset(executed_cases))
        return invalid
    if failed > 0:
        return CaseRun(rc, text, "assertion", frozenset(executed_cases))
    return invalid


def observe(work, test_cmd: str, timeout: float, env=None, *, changed=(),
            build_cmd: str | None = None, build_timeout: float | None = None) -> CaseRun:
    """Optionally build, run test_cmd through bash, and strictly classify TAP v13/v14 output."""
    if not test_cmd or not test_cmd.strip():
        return CaseRun(127, "", "unsupported")
    merged = {**os.environ, **env} if env else None
    if build_cmd and build_cmd.strip():
        btimeout = timeout if build_timeout is None else build_timeout
        failed = run_build(work, build_cmd, btimeout, env)
        if failed is not None:
            return failed
    # 'cmd && check' runs the TAP command alone so a trailing check's output cannot break the
    # strict TAP parse; each later '&&' segment must then exit 0.
    from mark_skeptic.node_observer import split_shell_chain
    chain = split_shell_chain(test_cmd)
    rest: list[str] = []
    if chain is not None and len(chain) > 1:
        test_cmd, rest = chain[0], chain[1:]
    shell = shutil.which("bash") or "sh"
    proc = run([shell, "-c", test_cmd], cwd=work, timeout=timeout, env=merged)
    result = classify_tap(proc.rc, proc.out, timed_out=proc.timed_out)
    if rest and result.ok:
        for seg in rest:
            check = run([shell, "-c", seg], cwd=work, timeout=timeout, env=merged)
            if not check.ok:
                return CaseRun(check.rc, check.out, "incomplete")
    return result
