"""Native Java / JUnit XML test observer for Gradle, Maven and compatible runners.

Before each run, stale JUnit XML reports in standard Gradle/Maven report directories are
removed and a filesystem mtime floor is recorded. After the process exits, only fresh,
well-formed, internally consistent JUnit XML reports written by that invocation are
accepted. Compilation, dependency, discovery, lifecycle, timeout, missing-toolchain,
stale/missing/malformed reports, zero-test runs, all-skipped runs, and <error> or
non-assertion failures are classified conservatively as "incomplete" (never "assertion").
"""
from __future__ import annotations

import os
import re
import shutil
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Sequence
from pathlib import Path

from mark_skeptic.evidence import CaseRun
from mark_skeptic.proc import run

_LIMIT = 8 * 1024 * 1024
_SKIP_DIRS = frozenset({".git", ".tmp", "node_modules", ".gradle"})
_LIFECYCLE_NAMES = frozenset({"initializationError", "classMethod", "executionError"})
_LIFECYCLE_NAME_RE = re.compile(r"@(?:BeforeAll|AfterAll|BeforeEach|AfterEach)\b")
_INFRA_OR_LIFECYCLE_RE = re.compile(
    r"\b("
    r"CompilationError|UnresolvedCompilationError|Unresolved compilation problem|"
    r"NoClassDefFoundError|ClassNotFoundException|NoSuchMethodError|NoSuchFieldError|"
    r"LinkageError|VerifyError|ExceptionInInitializerError|UnsupportedClassVersionError|"
    r"OutOfMemoryError|StackOverflowError|TestAbortedException|AssumptionViolatedException|"
    r"JUnitException|ParameterResolutionException|ExtensionConfigurationException|"
    r"PreconditionViolationException|BeforeAllCallback|AfterAllCallback|"
    r"BeforeEachCallback|AfterEachCallback"
    r")\b"
)
_ASSERTION_TYPE_RE = re.compile(
    r".*(?:AssertionError|AssertionFailedError|ComparisonFailure|MultipleFailuresError|AssertionFailed)"
)
_ASSERTION_TEXT_RE = re.compile(
    r"\b(?:AssertionError|AssertionFailedError|ComparisonFailure|MultipleFailuresError)\b"
)


def _resolve_extra_dirs(work: Path, env: dict[str, str] | None,
                        report_dirs: Iterable[str | Path] = ()) -> tuple[Path, ...]:
    root = work.resolve()
    raw: list[str | Path] = list(report_dirs)
    env_dir = (env or os.environ).get("MARK_SKEPTIC_JUNIT_DIR", "").strip()
    if env_dir:
        raw.append(env_dir)
    out: list[Path] = []
    for item in raw:
        p = Path(item)
        cand = (p if p.is_absolute() else root / p).resolve()
        try:
            cand.relative_to(root)
        except ValueError:
            continue
        out.append(cand)
    return tuple(out)


def _is_standard_report_dir(rel_parts: tuple[str, ...]) -> bool:
    for i in range(len(rel_parts) - 1):
        pair = (rel_parts[i], rel_parts[i + 1])
        if pair == ("build", "test-results"):
            return True
        if pair in (("target", "surefire-reports"), ("target", "failsafe-reports")):
            return True
    return False


def discover_report_xmls(work: Path, extra_dirs: Iterable[Path] = ()) -> list[Path]:
    """Locate JUnit XML files under standard Gradle/Maven report dirs (and optional extra_dirs)."""
    root = work.resolve()
    found: set[Path] = set()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
        cur = Path(dirpath)
        try:
            rel = cur.relative_to(root).parts
        except ValueError:
            continue
        if _is_standard_report_dir(rel):
            for name in filenames:
                if name.lower().endswith(".xml"):
                    found.add(cur / name)
    for extra in extra_dirs:
        if extra.is_dir():
            for p in extra.rglob("*.xml"):
                if p.is_file():
                    found.add(p.resolve())
    return sorted(found)


def clean_reports(work: Path, extra_dirs: Iterable[Path] = ()) -> None:
    """Remove pre-existing JUnit XML reports before launching a test command."""
    for xml_path in discover_report_xmls(work, extra_dirs):
        try:
            xml_path.unlink(missing_ok=True)
        except OSError:
            pass


def _mtime_floor_ns(work: Path) -> int:
    """Filesystem-consistent mtime floor recorded right before spawning the test command."""
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=work, prefix=".mark-junit-floor-", delete=False) as fh:
            tmp_path = Path(fh.name)
        return tmp_path.stat().st_mtime_ns
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def _parse_nonneg_int(val: str | None) -> int | None:
    if val is None:
        return None
    s = val.strip()
    if not s or not s.isdigit():
        return None
    return int(s)


def _is_verified_assertion(test_name: str, failure_el: ET.Element) -> bool:
    if test_name in _LIFECYCLE_NAMES or _LIFECYCLE_NAME_RE.search(test_name):
        return False
    ftype = (failure_el.attrib.get("type") or "").strip()
    msg = (failure_el.attrib.get("message") or "").strip()
    body = (failure_el.text or "").strip()
    haystack = f"{ftype}\n{msg}\n{body}"
    if _INFRA_OR_LIFECYCLE_RE.search(haystack):
        return False
    if ftype:
        simple = ftype.rsplit(".", 1)[-1].rsplit("$", 1)[-1]
        return bool(_ASSERTION_TYPE_RE.fullmatch(simple))
    return bool(_ASSERTION_TEXT_RE.search(f"{msg}\n{body}"))


def classify_junit_xml(rc: int, out: str, xml_docs: Sequence[tuple[str, bytes]], *,
                       timed_out: bool = False) -> CaseRun:
    """Strictly classify a completed Java test invocation from fresh JUnit XML bytes."""
    invalid = CaseRun(rc, out, "incomplete")
    if timed_out or rc < 0 or rc in (124, 126, 127) or rc > 125:
        return invalid
    if not xml_docs:
        return invalid
    total_bytes = sum(len(data) for _, data in xml_docs)
    if total_bytes == 0 or total_bytes > _LIMIT:
        return invalid

    all_cases: set[str] = set()
    executed_cases: set[str] = set()
    passed = failed = errored = skipped = non_assertion = 0

    for _, data in xml_docs:
        if not data:
            return invalid
        try:
            root = ET.fromstring(data)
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

        for suite in suites:
            tcs = [child for child in suite if child.tag == "testcase"]
            suite_failures = suite_errors = suite_skipped = 0
            for tc in tcs:
                classname = (tc.attrib.get("classname") or "").strip()
                name = (tc.attrib.get("name") or "").strip()
                if not classname or not name:
                    return invalid
                case_id = f"{classname}#{name}"
                if case_id in all_cases:
                    return invalid
                all_cases.add(case_id)

                skipped_els = [c for c in tc if c.tag == "skipped"]
                error_els = [c for c in tc if c.tag == "error"]
                failure_els = [c for c in tc if c.tag == "failure"]
                if skipped_els and (error_els or failure_els):
                    return invalid
                if skipped_els:
                    suite_skipped += 1
                    skipped += 1
                    continue
                executed_cases.add(case_id)
                if error_els:
                    suite_errors += 1
                    errored += 1
                    continue
                if failure_els:
                    suite_failures += 1
                    failed += 1
                    if not all(_is_verified_assertion(name, el) for el in failure_els):
                        non_assertion += 1
                    continue
                passed += 1

            for attr, actual in (("tests", len(tcs)), ("failures", suite_failures),
                                 ("errors", suite_errors), ("skipped", suite_skipped)):
                if attr in suite.attrib:
                    declared = _parse_nonneg_int(suite.attrib.get(attr))
                    if declared is None or declared != actual:
                        return invalid

    total = passed + failed + errored + skipped
    executed = passed + failed + errored
    if total == 0 or executed == 0:
        return invalid
    if errored > 0 or non_assertion > 0:
        return invalid
    if rc == 0:
        if failed == 0 and passed > 0:
            return CaseRun(0, out, "pass", frozenset(executed_cases))
        return invalid
    if failed > 0:
        return CaseRun(rc, out, "assertion", frozenset(executed_cases))
    return invalid


def observe(work: Path, test_cmd: str, timeout: float, env=None, *, changed=(),
            report_dirs: Iterable[str | Path] = ()) -> CaseRun:
    """Run test_cmd in work with clean report dirs and classify only fresh JUnit XML."""
    if not test_cmd or not test_cmd.strip():
        return CaseRun(127, "", "unsupported")
    merged = {**os.environ, **env} if env else dict(os.environ)
    extra_dirs = _resolve_extra_dirs(work, merged, report_dirs)
    clean_reports(work, extra_dirs)
    floor_ns = _mtime_floor_ns(work)

    shell = shutil.which("bash") or "sh"
    proc = run([shell, "-c", test_cmd], cwd=work, timeout=timeout, env=merged)
    if proc.timed_out or proc.rc < 0 or proc.rc in (124, 126, 127) or proc.rc > 125:
        return CaseRun(proc.rc, proc.out, "incomplete")

    xml_paths = discover_report_xmls(work, extra_dirs)
    if not xml_paths:
        return CaseRun(proc.rc, proc.out, "incomplete")

    xml_docs: list[tuple[str, bytes]] = []
    total_bytes = 0
    for xml_path in xml_paths:
        try:
            st = xml_path.stat()
            if st.st_mtime_ns < floor_ns:
                return CaseRun(proc.rc, proc.out, "incomplete")
            data = xml_path.read_bytes()
        except OSError:
            return CaseRun(proc.rc, proc.out, "incomplete")
        total_bytes += len(data)
        if total_bytes > _LIMIT:
            return CaseRun(proc.rc, proc.out, "incomplete")
        xml_docs.append((xml_path.name, data))

    return classify_junit_xml(proc.rc, proc.out, xml_docs, timed_out=proc.timed_out)
