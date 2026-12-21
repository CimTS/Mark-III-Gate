"""Strict CTest JUnit XML observer for --runner ctest.

Each invocation gets a fresh empty results directory for --output-junit <results>/ctest.xml.
Missing, stale, symlinked, path-traversing, oversized, DTD/entity-bearing, empty, skipped,
disabled, duplicate-case, crashed, timed-out, or errored runs fail closed as "incomplete".
"""
from __future__ import annotations

import os
import re
import shlex
import shutil
import stat
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from pathlib import Path

from mark_skeptic import junit_observer
from mark_skeptic.evidence import CaseRun
from mark_skeptic.generic_observer import run_build
from mark_skeptic.proc import run

MAX_XML_BYTES = junit_observer._LIMIT
_BAD_EXIT_CODES = frozenset({124, 126, 127})
_MAX_VALID_EXIT = 125
_CTEST_EXE_NAMES = frozenset({"ctest", "ctest.exe"})
_SHELL_METACHARS = frozenset({"|", "&", ";", "<", ">", "\x60", "$", "(", ")", "\n"})
_BAD_STATUSES = frozenset({"disabled", "notrun", "skipped"})
_NON_BEHAVIORAL_FAILURE_RE = re.compile(
    r"\b(?:timeout|timed\s+out|segfault|sigsegv|sigabrt|sigfpe|sigill|sigbus|sigkill|sigterm"
    r"|illegal|numerical|bus\s+error|subprocess\s+killed|subprocess\s+aborted|aborted|exception|not\s+run|notrun|bad_alloc|signal"
    r"|setup\s+error|fixture\s+setup|failed\s+to\s+start|could\s+not\s+find\s+executable)\b",
    re.IGNORECASE,
)
_DTD_OR_ENTITY_RE = re.compile(rb"<!(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_CTEST_ENV_VAR = "MARK_SKEPTIC_CTEST_JUNIT"
_JUNIT_FILENAME = "ctest.xml"


def is_behavioral_failure(el: ET.Element) -> bool:
    """Return True only when a JUnit <failure> reflects a genuine test assertion failure."""
    parts = [
        el.attrib.get("message") or "",
        el.attrib.get("type") or "",
        "".join(el.itertext()),
    ]
    combined = " ".join(parts)
    return _NON_BEHAVIORAL_FAILURE_RE.search(combined) is None


def split_ctest_cmd(test_cmd: str) -> tuple[str, list[str]] | None:
    """(ctest executable, args) for a direct shell-free ctest invocation, else None."""
    if not test_cmd or not test_cmd.strip() or any(ch in _SHELL_METACHARS for ch in test_cmd):
        return None
    try:
        args = shlex.split(test_cmd)
    except ValueError:
        return None
    if args and Path(args[0]).name.lower() in _CTEST_EXE_NAMES:
        return args[0], args[1:]
    return None


def _has_output_junit_flag(args: Sequence[str]) -> bool:
    return any(a == "--output-junit" or a.startswith("--output-junit=") for a in args)


def read_junit_file(results_dir: Path, junit_path: Path, floor_ns: int) -> bytes | None:
    """Read a fresh, regular, bounded JUnit XML file strictly contained inside results_dir."""
    if results_dir.is_symlink() or not results_dir.is_dir():
        return None
    try:
        rel = junit_path.relative_to(results_dir)
    except ValueError:
        return None
    if not rel.parts or ".." in rel.parts:
        return None
    cur = results_dir
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            return None
    try:
        st = junit_path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_mtime_ns < floor_ns:
        return None
    try:
        with junit_path.open("rb") as fh:
            data = fh.read(MAX_XML_BYTES + 1)
    except OSError:
        return None
    if not data or len(data) > MAX_XML_BYTES:
        return None
    return data


def classify_ctest_xml(rc: int, out: str, xml_data: bytes, *, timed_out: bool = False) -> CaseRun:
    """Strictly classify a completed CTest invocation from fresh JUnit XML bytes."""
    invalid = CaseRun(rc, out, "incomplete")
    if timed_out or rc < 0 or rc in _BAD_EXIT_CODES or rc > _MAX_VALID_EXIT:
        return invalid
    if not xml_data or len(xml_data) > MAX_XML_BYTES or _DTD_OR_ENTITY_RE.search(xml_data):
        return invalid
    try:
        root = ET.fromstring(xml_data)
    except ET.ParseError:
        return invalid
    if root.tag == "testsuite":
        suites = [root]
    elif root.tag == "testsuites":
        suites = [child for child in root if child.tag == "testsuite"]
        if not suites:
            return invalid
    else:
        return invalid

    all_cases: set[str] = set()
    passed = 0
    failed = 0

    for suite in suites:
        suite_name = (suite.attrib.get("name") or "").strip()
        tcs = [child for child in suite if child.tag == "testcase"]
        suite_failures = 0
        for tc in tcs:
            name = (tc.attrib.get("name") or "").strip()
            if not name:
                return invalid
            classname = (tc.attrib.get("classname") or "").strip()
            prefix = classname or suite_name
            case_id = f"{prefix}#{name}" if prefix else name
            if case_id in all_cases:
                return invalid
            all_cases.add(case_id)

            status = (tc.attrib.get("status") or "").strip().lower()
            if status in _BAD_STATUSES:
                return invalid
            if any(c.tag in ("skipped", "error") for c in tc):
                return invalid

            failure_els = [c for c in tc if c.tag == "failure"]
            if failure_els:
                if not all(is_behavioral_failure(el) for el in failure_els):
                    return invalid
                suite_failures += 1
                failed += 1
            else:
                if status == "fail":
                    return invalid
                passed += 1

        for attr, actual in (
            ("tests", len(tcs)),
            ("failures", suite_failures),
            ("errors", 0),
            ("skipped", 0),
            ("disabled", 0),
        ):
            if attr in suite.attrib:
                declared = junit_observer._parse_nonneg_int(suite.attrib.get(attr))
                if declared is None or declared != actual:
                    return invalid

    if passed + failed == 0:
        return invalid
    if rc == 0:
        return CaseRun(0, out, "pass", frozenset(all_cases)) if failed == 0 else invalid
    return CaseRun(rc, out, "assertion", frozenset(all_cases)) if failed > 0 else invalid


def observe(work: Path, test_cmd: str, timeout: float, env=None, *, changed=(),
            build_cmd: str | None = None, build_timeout: float | None = None) -> CaseRun:
    """Optionally build, run CTest with a fresh JUnit output directory, and classify strictly."""
    if not test_cmd or not test_cmd.strip():
        return CaseRun(127, "", "unsupported")
    merged = {**os.environ, **env} if env else dict(os.environ)
    if build_cmd and build_cmd.strip():
        btimeout = timeout if build_timeout is None else build_timeout
        failed = run_build(work, build_cmd, btimeout, merged)
        if failed is not None:
            return failed

    with tempfile.TemporaryDirectory(prefix="mark-ctest-results-") as tmp_dir:
        results_dir = Path(tmp_dir)
        junit_path = results_dir / _JUNIT_FILENAME
        merged[_CTEST_ENV_VAR] = str(junit_path)
        floor_ns = junit_observer.mtime_floor_ns(results_dir)

        split = split_ctest_cmd(test_cmd)
        if split is not None:
            exe, args = split
            if _has_output_junit_flag(args):
                return CaseRun(127, "", "incomplete")
            argv = [exe, *args]
            if "--no-tests=error" not in args:
                argv.append("--no-tests=error")
            argv.extend(["--output-junit", str(junit_path)])
            proc = run(argv, cwd=work, timeout=timeout, env=merged)
        else:
            shell = shutil.which("bash") or "sh"
            proc = run([shell, "-c", test_cmd], cwd=work, timeout=timeout, env=merged)

        data = read_junit_file(results_dir, junit_path, floor_ns)
        if data is None:
            return CaseRun(proc.rc, proc.out, "incomplete")
        return classify_ctest_xml(proc.rc, proc.out, data, timed_out=proc.timed_out)
