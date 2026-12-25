"""First-class Godot test observer (GdUnit4, GUT, and fresh JUnit XML).

Runs an optional build command followed by the Godot test command through bash,
strips ANSI escape sequences, and strictly classifies test outcomes:
- Priority 1: fresh JUnit XML reports from junit_dir / MARK_SKEPTIC_JUNIT_DIR
  or work/reports/report_*/results.xml (mtime >= run start, no XXE, no skips).
- Priority 2: GdUnit4 CLI output with per-case sha256 IDs and Overall Summary
  cross-checking.
- Priority 3: GUT CLI output with per-case sha256 IDs and summary cross-checking.
- Priority 4: Lightweight SceneTree runner CLI output ('ok   <suite.gd>:<case>' /
  'FAIL <suite.gd>:<case>' with '<total> tests, <failures> failures' summary).

Script parse/load failures, infrastructure exit codes (2, 3, 103, 104, 105,
124, 126, 127), skipped/pending tests, zero-test runs, duplicate case names,
stale reports, and rc/result mismatches always fail closed as "incomplete".
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import signal
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Sequence
from pathlib import Path

from mark_skeptic import junit_observer, scope
from mark_skeptic.evidence import CaseRun
from mark_skeptic.generic_observer import run_build
from mark_skeptic.proc import run

_LIMIT = 8 * 1024 * 1024
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")
_XXE_RE = re.compile(rb"<!(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)

_INFRA_RCS = frozenset({2, 3, 103, 104, 105, 124, 126, 127})
_PASS_RCS = frozenset({0, 101})
_FAIL_RCS = frozenset({1, 100})
_ABORT_RCS = frozenset({134, -int(signal.SIGABRT)})
_CRASH_RCS = frozenset({
    132, 135, 136, 139,
    -int(signal.SIGILL), -int(signal.SIGBUS), -int(signal.SIGFPE), -int(signal.SIGSEGV),
})

_FATAL_LOAD_RE = re.compile(
    r"SCRIPT ERROR:\s*Parse Error"
    r"|Failed to load script"
    r"|Could not parse"
    r"|gdtest:\s*FAIL\s*\(no test cases ran\)"
    r"|gdtest:\s*test path not found"
    r"|gdtest:\s*no Godot binary"
)
_SCRIPT_ERROR_RE = re.compile(r"SCRIPT ERROR:\s*(.+)")
_AT_LOC_RE = re.compile(r"\bat:\s+.*?\(([^()]+):\d+\)")
_NONEXISTENT_FN_RE = re.compile(
    r"Nonexistent function\b|Invalid call\.\s*Nonexistent function\b", re.IGNORECASE
)
_ASSERT_MSG_RE = re.compile(r"\b(?:Expecting:|Assertion failed|assert_|FAILED:)", re.IGNORECASE)

# GdUnit4 patterns
_GDUNIT_INLINE_RE = re.compile(
    r"^(?:\s*[-|+*>\u251c\u2514\u2500]*\s*)?"
    r"(?P<suite>(?:res://)?[^\s>:]+\.gd)\s*(?:>|->)\s*"
    r"(?P<name>[A-Za-z0-9_.\-/()\[\], ]+?)\s+"
    r"\[?(?P<status>PASSED|FAILED|ERROR|SKIPPED)\]?(?:\s+.*)?$"
)
_GDUNIT_SUITE_HDR_RE = re.compile(
    r"^\s*(?:(?:Run\s+Test\s+Suite|Execute\s+test\s+suite|Test\s+Suite|Suite:?)\s+)?"
    r"(?P<suite>res://[^\s]+\.gd)(?:\s+(?:STARTED|PASSED|FAILED|ERROR|SKIPPED|\d+.*))?\s*$",
    re.IGNORECASE,
)
_GDUNIT_TREE_RE = re.compile(
    r"^\s*(?:\|--|\|-|`--|`-|\u251c\u2500|\u2514\u2500|\|)\s*"
    r"(?P<name>[A-Za-z0-9_.\-/()\[\],]+)\s+(?:\.+\s+)?"
    r"\[?(?P<status>PASSED|FAILED|ERROR|SKIPPED)\]?(?:\s+.*)?$"
)
_GDUNIT_INDENTED_RE = re.compile(
    r"^\s+(?P<name>test_[A-Za-z0-9_.\-/()\[\]]+)\s+(?:\.+\s+)?"
    r"\[?(?P<status>PASSED|FAILED|ERROR|SKIPPED)\]?(?:\s+.*)?$"
)
_GDUNIT_SUMMARY_RE = re.compile(
    r"Overall Summary:\s*(?P<total>\d+)\s+test\s+cases?(?P<rest>.*)", re.IGNORECASE
)

# GUT patterns
_GUT_SUITE_RE = re.compile(r"^/?(?P<suite>res://\S+\.gd)\s*$")
_GUT_TEST_RE = re.compile(
    r"^\s*\*\s+(?P<name>[A-Za-z0-9_.\-/()\[\]]+)"
    r"(?:\s*(?:-|:)?\s*\[?(?P<status>PASSED|FAILED|PENDING|SKIPPED)\]?)?\s*$"
)
_GUT_STATUS_RE = re.compile(r"^\s+\[?(?P<status>PASSED|FAILED|PENDING|SKIPPED)\]?(?:\s+.*)?$")
_GUT_TOTAL_TESTS_RE = re.compile(r"^\s*Tests\s*:?\s*(\d+)\s*$")
_GUT_PASSING_RE = re.compile(r"^\s*Passing Tests\s*:?\s*(\d+)\s*$")
_GUT_FAILING_RE = re.compile(r"^\s*Failing Tests\s*:?\s*(\d+)\s*$")
_GUT_PENDING_RE = re.compile(r"^\s*(?:Pending|Risks/Pending|Risky/Pending)\s*:?\s*(\d+)\s*$")

# Lightweight SceneTree runner patterns (e.g. tests/run_tests.gd)
_SCENETREE_CASE_RE = re.compile(
    r"^(?P<status>ok|FAIL)\s+(?P<suite>(?:res://)?[^\s:]+\.gd):(?P<name>[A-Za-z0-9_.\-/()\[\]]+)\s*$"
)
_SCENETREE_LOAD_FAIL_RE = re.compile(
    r"^FAIL\s+(?:load\s+\S+|no\s+test_\s+methods\s+in\s+\S+|missing\s+test\s+file\b)"
)
_SCENETREE_SUMMARY_RE = re.compile(
    r"^(?P<total>\d+)\s+tests?,\s+(?P<failures>\d+)\s+failures?\s*$"
)


def strip_ansi(text: str) -> str:
    """Remove ANSI CSI color/style escape sequences."""
    return _ANSI_RE.sub("", text)


def _hash_case(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _extract_count(text: str, pattern: str) -> int | None:
    m = re.search(pattern, text, re.IGNORECASE)
    return int(m.group(1)) if m else None


def _discover_godot_xmls(work: Path, extra_dirs: Sequence[Path]) -> list[Path]:
    root = work.resolve()
    found: set[Path] = set()
    for p in junit_observer.discover_xmls_in_dirs(extra_dirs, root=root):
        found.add(p)
    reports = root / "reports"
    if not reports.is_symlink() and reports.is_dir():
        for sub in reports.iterdir():
            if sub.is_symlink() or not sub.is_dir() or not sub.name.startswith("report_"):
                continue
            cand = sub / "results.xml"
            if cand.is_symlink() or not cand.is_file():
                continue
            try:
                resolved = cand.resolve(strict=True)
            except (OSError, RuntimeError):
                continue
            if resolved.is_relative_to(root) and resolved.is_file():
                found.add(resolved)
    return sorted(found)


def _xml_has_skipped(data: bytes) -> bool:
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        return True
    return any(True for _ in root.iter("skipped"))


def _xml_suite_outcomes(xml_docs: Sequence[tuple[str, bytes]]) -> tuple[set[str], set[str]]:
    passed_suites: set[str] = set()
    failed_suites: set[str] = set()
    for _, data in xml_docs:
        try:
            root = ET.fromstring(data)
        except ET.ParseError:
            continue
        for tc in root.iter("testcase"):
            suite = (tc.attrib.get("classname") or "").strip()
            if not suite:
                continue
            has_fail = any(child.tag in ("failure", "error") for child in tc)
            if has_fail:
                failed_suites.add(suite)
            else:
                passed_suites.add(suite)
    return passed_suites, failed_suites


def _normalize_godot_loc(loc: str) -> str:
    s = loc.strip().replace("\\", "/").removeprefix("res://")
    return scope.normalize(s)


def _matches_changed_prod(loc: str, changed: Iterable[str]) -> bool:
    norm = _normalize_godot_loc(loc)
    if not norm or scope.is_godot_test_path(norm):
        return False
    for path in changed:
        c = scope.normalize(path)
        if not c or scope.is_godot_test_path(c):
            continue
        if norm == c or norm.endswith("/" + c) or c.endswith("/" + norm):
            return True
    return False


def _matches_any_suite(loc: str, suites: Iterable[str]) -> bool:
    norm = _normalize_godot_loc(loc)
    if not norm:
        return False
    for suite in suites:
        s = _normalize_godot_loc(suite)
        if not s:
            continue
        if norm == s or norm.endswith("/" + s) or s.endswith("/" + norm):
            return True
    return False


def _is_passing_only_test_loc(
    loc: str,
    passed_suites: Iterable[str],
    failed_suites: Iterable[str],
) -> bool:
    norm = _normalize_godot_loc(loc)
    if not norm or not scope.is_godot_test_path(norm):
        return False
    return _matches_any_suite(loc, passed_suites) and not _matches_any_suite(loc, failed_suites)


def _is_script_error_boundary(line: str) -> bool:
    stripped = line.strip()
    return bool(
        not stripped
        or _SCRIPT_ERROR_RE.search(line)
        or _GDUNIT_INLINE_RE.match(line)
        or _GDUNIT_SUITE_HDR_RE.match(line)
        or _GDUNIT_TREE_RE.match(line)
        or _GDUNIT_INDENTED_RE.match(line)
        or _GDUNIT_SUMMARY_RE.search(line)
        or _GUT_SUITE_RE.match(line)
        or _GUT_TEST_RE.match(line)
        or _GUT_STATUS_RE.match(line)
        or _GUT_TOTAL_TESTS_RE.match(line)
        or _GUT_PASSING_RE.match(line)
        or _GUT_FAILING_RE.match(line)
        or _GUT_PENDING_RE.match(line)
        or _SCENETREE_CASE_RE.match(line)
        or _SCENETREE_LOAD_FAIL_RE.match(line)
        or _SCENETREE_SUMMARY_RE.match(line)
        or stripped in ("Totals", "Totals:")
    )


def _analyze_script_errors(
    clean_out: str,
    changed: Iterable[str],
    *,
    passed_suites: Iterable[str] = (),
    failed_suites: Iterable[str] = (),
) -> str:
    """Inspect runtime SCRIPT ERROR blocks on failed runs.

    Returns:
      ""           - no SCRIPT ERROR blocks found (normal assertion)
      "incomplete" - Nonexistent function in test code (missing API, not red-first)
      "production" - runtime SCRIPT ERROR originated in a changed production file
      "callfail"   - runtime SCRIPT ERROR in test code without an assertion failure
      "assertion"  - runtime SCRIPT ERROR accompanied by an assertion failure
    """
    lines = clean_out.splitlines()
    errors: list[tuple[str, str]] = []
    for idx, line in enumerate(lines):
        m = _SCRIPT_ERROR_RE.search(line)
        if not m:
            continue
        msg = m.group(1).strip()
        loc = ""
        for probe in lines[idx + 1 :]:
            if _is_script_error_boundary(probe):
                break
            am = _AT_LOC_RE.search(probe)
            if am:
                loc = am.group(1).strip()
                break
        if _is_passing_only_test_loc(loc, passed_suites, failed_suites):
            continue
        errors.append((msg, loc))
    if not errors:
        return ""
    for msg, loc in errors:
        if _NONEXISTENT_FN_RE.search(msg) and (
            not loc
            or scope.is_godot_test_path(_normalize_godot_loc(loc))
            or not _matches_changed_prod(loc, changed)
        ):
            return "incomplete"
    if any(loc and _matches_changed_prod(loc, changed) for _, loc in errors):
        return "production"
    if _ASSERT_MSG_RE.search(clean_out):
        return "assertion"
    return "callfail"


def _parse_gdunit_cli(
    clean_out: str,
) -> tuple[bool, set[str], int, int, int, int, int | None, int | None, set[str], set[str]] | None:
    """Parse GdUnit4 CLI output.

    Returns None when output does not look like GdUnit4 at all;
    returns (valid, case_keys, passed, failed, errored, skipped,
    summary_failed, summary_errors) otherwise.
    """
    lines = clean_out.splitlines()
    current_suite = ""
    cases: set[str] = set()
    passed_suites: set[str] = set()
    failed_suites: set[str] = set()
    passed = failed = errored = skipped = 0
    saw_summary = False
    summary_valid = True
    summary_total: int | None = None
    summary_passed: int | None = None
    summary_failed: int | None = None
    summary_skipped: int | None = None
    summary_errors: int | None = None
    duplicate = False

    for idx, raw_line in enumerate(lines):
        line = raw_line.rstrip("\r")
        sm = _GDUNIT_SUMMARY_RE.search(line)
        if sm:
            saw_summary = True
            summary_total = int(sm.group("total"))
            blob = sm.group("rest") or ""
            if idx + 1 < len(lines) and "|" in lines[idx + 1]:
                blob = blob + " " + lines[idx + 1]
            summary_skipped = _extract_count(blob, r"(\d+)\s+skipped\b")
            summary_errors = _extract_count(blob, r"(\d+)\s+errors?\b")
            summary_failed = _extract_count(blob, r"(\d+)\s+(?:failed|failures?)\b")
            summary_passed = _extract_count(blob, r"(\d+)\s+passed\b")
            continue

        m = _GDUNIT_INLINE_RE.match(line)
        if m:
            suite = m.group("suite").strip()
            name = m.group("name").strip()
            status = m.group("status")
            current_suite = suite
        else:
            sh = _GDUNIT_SUITE_HDR_RE.match(line)
            if sh:
                current_suite = sh.group("suite").strip()
                continue
            tm = _GDUNIT_TREE_RE.match(line) or (current_suite and _GDUNIT_INDENTED_RE.match(line))
            if not tm:
                continue
            suite = current_suite or "gdunit"
            name = tm.group("name").strip()
            status = tm.group("status")

        key = f"{suite}::{name}"
        if key in cases:
            duplicate = True
        cases.add(key)
        if status == "PASSED":
            passed += 1
            passed_suites.add(suite)
        elif status == "FAILED":
            failed += 1
            failed_suites.add(suite)
        elif status == "ERROR":
            errored += 1
            failed_suites.add(suite)
        elif status == "SKIPPED":
            skipped += 1

    if not cases and not saw_summary:
        return None
    if duplicate or not cases:
        return (
            False, cases, passed, failed, errored, skipped,
            summary_failed, summary_errors, passed_suites, failed_suites,
        )
    if saw_summary:
        if summary_total == 0 or (summary_total is not None and len(cases) != summary_total):
            summary_valid = False
        if summary_skipped is not None and summary_skipped > 0:
            summary_valid = False
        if summary_passed is not None and summary_passed != passed:
            summary_valid = False
        if failed == 0:
            if summary_errors is not None and summary_errors > 0:
                summary_valid = False
            if summary_failed is not None and summary_failed > 0:
                summary_valid = False
        elif (
            (summary_failed is not None or summary_errors is not None)
            and (summary_failed or 0) + (summary_errors or 0) < failed
        ):
            # GdUnit4 uses soft assertions, so Overall Summary counts total
            # failed assertions and runtime errors across all failing cases.
            summary_valid = False
    return (
        summary_valid, cases, passed, failed, errored, skipped,
        summary_failed, summary_errors, passed_suites, failed_suites,
    )


def _parse_gut_cli(
    clean_out: str,
) -> tuple[bool, set[str], int, int, int, set[str], set[str]] | None:
    """Parse GUT CLI output.

    Returns None when output does not look like GUT at all;
    returns (valid, case_keys, passed, failed, skipped_or_pending) otherwise.
    """
    lines = clean_out.splitlines()
    current_suite = "gut"
    pending_test: str | None = None
    cases: set[str] = set()
    passed_suites: set[str] = set()
    failed_suites: set[str] = set()
    passed = failed = pending = 0
    duplicate = False
    malformed = False
    gut_tests: int | None = None
    gut_passing: int | None = None
    gut_failing: int | None = None
    gut_pending: int | None = None

    def record(suite: str, name: str, status: str) -> None:
        nonlocal passed, failed, pending, duplicate
        key = f"{suite}::{name}"
        if key in cases:
            duplicate = True
        cases.add(key)
        if status == "PASSED":
            passed += 1
            passed_suites.add(suite)
        elif status == "FAILED":
            failed += 1
            failed_suites.add(suite)
        else:
            pending += 1

    for raw_line in lines:
        line = raw_line.rstrip("\r")
        sh = _GUT_SUITE_RE.match(line)
        if sh:
            if pending_test is not None:
                malformed = True
                pending_test = None
            current_suite = sh.group("suite").strip()
            continue

        tm = _GUT_TEST_RE.match(line)
        if tm:
            if pending_test is not None:
                malformed = True
                pending_test = None
            name = tm.group("name").strip()
            status = tm.group("status")
            if status:
                record(current_suite, name, status)
            else:
                pending_test = name
            continue

        if pending_test is not None:
            stm = _GUT_STATUS_RE.match(line)
            if stm:
                record(current_suite, pending_test, stm.group("status"))
                pending_test = None
                continue

        m = _GUT_TOTAL_TESTS_RE.match(line)
        if m:
            gut_tests = int(m.group(1))
            continue
        m = _GUT_PASSING_RE.match(line)
        if m:
            gut_passing = int(m.group(1))
            continue
        m = _GUT_FAILING_RE.match(line)
        if m:
            gut_failing = int(m.group(1))
            continue
        m = _GUT_PENDING_RE.match(line)
        if m:
            gut_pending = int(m.group(1))
            continue

    saw_summary = any(v is not None for v in (gut_tests, gut_passing, gut_failing, gut_pending))
    if not cases and not saw_summary and pending_test is None:
        return None
    if pending_test is not None or malformed or duplicate or not cases:
        return (False, cases, passed, failed, pending, passed_suites, failed_suites)
    valid = True
    if gut_tests is not None and (gut_tests == 0 or len(cases) != gut_tests):
        valid = False
    if gut_passing is not None and gut_passing != passed:
        valid = False
    if gut_failing is not None and gut_failing != failed:
        valid = False
    if gut_pending is not None and gut_pending > 0:
        valid = False
    return (valid, cases, passed, failed, pending, passed_suites, failed_suites)


def _parse_scenetree_cli(
    clean_out: str,
) -> tuple[bool, set[str], int, int, set[str], set[str]] | None:
    """Parse lightweight Godot SceneTree runner output.

    Expects per-case lines ('ok   <suite.gd>:<case>' / 'FAIL <suite.gd>:<case>')
    and a closing '<total> tests, <failures> failures' summary line.
    Returns None when output does not look like a SceneTree runner at all.
    """
    cases: set[str] = set()
    passed_suites: set[str] = set()
    failed_suites: set[str] = set()
    passed = failed = 0
    duplicate = False
    load_fail = False
    summary_count = 0
    summary_total: int | None = None
    summary_failures: int | None = None

    for raw_line in clean_out.splitlines():
        line = raw_line.rstrip("\r")
        if _SCENETREE_LOAD_FAIL_RE.match(line):
            load_fail = True
            continue
        sm = _SCENETREE_SUMMARY_RE.match(line)
        if sm:
            summary_count += 1
            summary_total = int(sm.group("total"))
            summary_failures = int(sm.group("failures"))
            continue
        cm = _SCENETREE_CASE_RE.match(line)
        if not cm:
            continue
        suite = cm.group("suite").strip()
        name = cm.group("name").strip()
        status = cm.group("status")
        key = f"{suite}::{name}"
        if key in cases:
            duplicate = True
        cases.add(key)
        if status == "ok":
            passed += 1
            passed_suites.add(suite)
        else:
            failed += 1
            failed_suites.add(suite)

    if not cases and summary_count == 0 and not load_fail:
        return None
    if load_fail or duplicate or not cases or summary_count != 1:
        return (False, cases, passed, failed, passed_suites, failed_suites)
    valid = True
    if summary_total is None or summary_total == 0 or len(cases) != summary_total:
        valid = False
    if summary_failures is None:
        valid = False
    elif failed == 0:
        if summary_failures != 0:
            valid = False
    elif summary_failures < failed:
        # Soft-assertion runners count each failed check() call, so total
        # failures in the summary can exceed the number of failing test cases.
        valid = False
    return (valid, cases, passed, failed, passed_suites, failed_suites)


def _finalize_parsed(rc: int, clean_out: str, cases: set[str], *,
                     passed: int, failed: int, errored: int, skipped: int,
                     changed: Iterable[str],
                     summary_failed: int | None = None,
                     summary_errors: int | None = None,
                     passed_suites: Iterable[str] = (),
                     failed_suites: Iterable[str] = ()) -> CaseRun:
    invalid = CaseRun(rc, clean_out, "incomplete")
    if not cases or skipped > 0 or errored > 0:
        return invalid
    hashed = frozenset(_hash_case(k) for k in cases)
    if rc in _PASS_RCS:
        if failed == 0 and passed > 0:
            return CaseRun(0, clean_out, "pass", hashed)
        return invalid
    if rc in _FAIL_RCS:
        if failed == 0:
            return invalid
        script_kind = _analyze_script_errors(
            clean_out, changed, passed_suites=passed_suites, failed_suites=failed_suites,
        )
        if script_kind == "incomplete":
            return invalid
        if script_kind in ("production", "callfail"):
            return CaseRun(rc, clean_out, script_kind, hashed)
        if (summary_errors or 0) > 0 and (summary_failed or 0) == 0:
            return invalid
        return CaseRun(rc, clean_out, "assertion", hashed)
    return invalid


def classify_godot_output(rc: int, out: str, *, changed: Iterable[str] = (),
                          timed_out: bool = False, built: bool = False) -> CaseRun:
    """Strictly classify Godot CLI output (GdUnit4, GUT, or SceneTree) into a CaseRun."""
    clean_out = strip_ansi(out or "")
    invalid = CaseRun(rc, clean_out, "incomplete")
    if timed_out or len(clean_out) > _LIMIT:
        return invalid
    if built:
        if rc in _ABORT_RCS:
            return CaseRun(rc, clean_out, "assertion")
        if rc in _CRASH_RCS:
            return CaseRun(rc, clean_out, "callfail")
    if rc < 0 or rc in _INFRA_RCS or rc > 125:
        return invalid
    if _FATAL_LOAD_RE.search(clean_out):
        return invalid

    gd = _parse_gdunit_cli(clean_out)
    if gd is not None:
        (
            valid, cases, passed, failed, errored, skipped,
            summary_failed, summary_errors, passed_suites, failed_suites,
        ) = gd
        if not valid:
            return invalid
        return _finalize_parsed(
            rc, clean_out, cases,
            passed=passed, failed=failed, errored=errored, skipped=skipped,
            changed=changed,
            summary_failed=summary_failed, summary_errors=summary_errors,
            passed_suites=passed_suites, failed_suites=failed_suites,
        )

    gut = _parse_gut_cli(clean_out)
    if gut is not None:
        valid, cases, passed, failed, skipped, passed_suites, failed_suites = gut
        if not valid:
            return invalid
        return _finalize_parsed(
            rc, clean_out, cases,
            passed=passed, failed=failed, errored=0, skipped=skipped,
            changed=changed,
            passed_suites=passed_suites, failed_suites=failed_suites,
        )

    st = _parse_scenetree_cli(clean_out)
    if st is not None:
        valid, cases, passed, failed, passed_suites, failed_suites = st
        if not valid:
            return invalid
        return _finalize_parsed(
            rc, clean_out, cases,
            passed=passed, failed=failed, errored=0, skipped=0,
            changed=changed,
            passed_suites=passed_suites, failed_suites=failed_suites,
        )

    return invalid


def _classify_fresh_junit_xmls(rc: int, clean_out: str, xml_docs: Sequence[tuple[str, bytes]], *,
                               changed: Iterable[str], timed_out: bool) -> CaseRun:
    invalid = CaseRun(rc, clean_out, "incomplete")
    if timed_out or rc < 0 or rc in _INFRA_RCS or rc > 125:
        return invalid
    if rc not in _PASS_RCS and rc not in _FAIL_RCS:
        return invalid
    if _FATAL_LOAD_RE.search(clean_out):
        return invalid
    for _, data in xml_docs:
        if not data or _XXE_RE.search(data) or _xml_has_skipped(data):
            return invalid
    eff_rc = 0 if rc == 101 else rc
    res = junit_observer.classify_junit_xml(eff_rc, clean_out, xml_docs, timed_out=timed_out)
    if res.outcome == "incomplete" or not res.cases:
        return invalid
    hashed = frozenset(_hash_case(c) for c in res.cases)
    if res.ok:
        return CaseRun(0, clean_out, "pass", hashed)
    passed_suites, failed_suites = _xml_suite_outcomes(xml_docs)
    script_kind = _analyze_script_errors(
        clean_out, changed, passed_suites=passed_suites, failed_suites=failed_suites,
    )
    if script_kind == "incomplete":
        return invalid
    outcome = script_kind if script_kind in ("production", "callfail") else res.outcome
    return CaseRun(rc, clean_out, outcome, hashed)


def observe(work: Path, test_cmd: str, timeout: float, env=None, *, changed=(),
            build_cmd: str | None = None, build_timeout: float | None = None,
            junit_dir: str | None = None) -> CaseRun:
    """Optionally build, run a Godot test command, and classify JUnit XML or GdUnit4/GUT output."""
    if not test_cmd or not test_cmd.strip():
        return CaseRun(127, "", "unsupported")
    merged = {**os.environ, **env} if env else dict(os.environ)
    extra_dirs = junit_observer.resolve_report_dirs(
        work, merged, (junit_dir,) if junit_dir else (), env_fallback_only=True,
    )
    junit_observer.clean_xmls(_discover_godot_xmls(work, extra_dirs), root=work)
    built = False
    if build_cmd and build_cmd.strip():
        btimeout = timeout if build_timeout is None else build_timeout
        failed = run_build(work, build_cmd, btimeout, merged)
        if failed is not None:
            return failed
        junit_observer.clean_xmls(_discover_godot_xmls(work, extra_dirs), root=work)
        built = True

    floor_ns = junit_observer.mtime_floor_ns(work)
    shell = shutil.which("bash") or "sh"
    proc = run([shell, "-c", test_cmd], cwd=work, timeout=timeout, env=merged)
    clean_out = strip_ansi(proc.out)
    if proc.timed_out:
        return CaseRun(proc.rc, clean_out, "incomplete")

    xml_paths = _discover_godot_xmls(work, extra_dirs)
    if xml_paths:
        xml_docs: list[tuple[str, bytes]] = []
        total_bytes = 0
        work_res = work.resolve()
        for xml_path in xml_paths:
            if xml_path.is_symlink():
                return CaseRun(proc.rc, clean_out, "incomplete")
            try:
                resolved = xml_path.resolve(strict=True)
                if not resolved.is_relative_to(work_res):
                    return CaseRun(proc.rc, clean_out, "incomplete")
                st = resolved.stat()
                if st.st_mtime_ns < floor_ns:
                    return CaseRun(proc.rc, clean_out, "incomplete")
                with resolved.open("rb") as fh:
                    data = fh.read(_LIMIT - total_bytes + 1)
            except (OSError, RuntimeError):
                return CaseRun(proc.rc, clean_out, "incomplete")
            total_bytes += len(data)
            if total_bytes > _LIMIT:
                return CaseRun(proc.rc, clean_out, "incomplete")
            xml_docs.append((xml_path.name, data))
        return _classify_fresh_junit_xmls(
            proc.rc, clean_out, xml_docs, changed=changed, timed_out=proc.timed_out,
        )

    return classify_godot_output(
        proc.rc, clean_out, changed=changed, timed_out=proc.timed_out, built=built,
    )
