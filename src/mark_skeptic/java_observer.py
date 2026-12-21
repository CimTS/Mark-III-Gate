"""Native Java / JUnit XML test observer for Gradle, Maven and compatible runners.

Delegates JUnit XML cleaning, mtime-floor enforcement, and strict parsing to junit_observer,
adding standard Gradle/Maven report directory discovery and strict Java assertion checks.
Compilation, dependency, discovery, lifecycle, timeout, missing-toolchain, stale/missing/
malformed reports, zero-test runs, all-skipped runs, and <error> or non-assertion failures
are classified conservatively as "incomplete" (never "assertion").
"""
from __future__ import annotations

import os
import re
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Sequence
from pathlib import Path

from mark_skeptic import junit_observer
from mark_skeptic.evidence import CaseRun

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


def _is_standard_report_dir(rel_parts: tuple[str, ...]) -> bool:
    for i in range(len(rel_parts) - 1):
        pair = (rel_parts[i], rel_parts[i + 1])
        if pair == ("build", "test-results"):
            return True
        if pair in (("target", "surefire-reports"), ("target", "failsafe-reports")):
            return True
    return False


def discover_report_xmls(work: Path, extra_dirs: Iterable[Path] = ()) -> list[Path]:
    """Locate non-symlink JUnit XML files under standard Gradle/Maven report dirs (and optional extra_dirs)."""
    root = work.resolve()
    found: set[Path] = set()
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        cur = Path(dirpath)
        dirnames[:] = [
            d for d in dirnames
            if d not in _SKIP_DIRS and not (cur / d).is_symlink()
        ]
        try:
            rel = cur.relative_to(root).parts
        except ValueError:
            continue
        if _is_standard_report_dir(rel):
            for name in filenames:
                if not name.lower().endswith(".xml"):
                    continue
                cand = cur / name
                if cand.is_symlink():
                    continue
                try:
                    resolved = cand.resolve(strict=True)
                except (OSError, RuntimeError):
                    continue
                if resolved.is_relative_to(root) and resolved.is_file():
                    found.add(resolved)
    for p in junit_observer.discover_xmls_in_dirs(extra_dirs, root=root):
        found.add(p)
    return sorted(found)


def clean_reports(work: Path, extra_dirs: Iterable[Path] = ()) -> None:
    """Remove pre-existing JUnit XML reports before launching a test command."""
    junit_observer.clean_xmls(discover_report_xmls(work, extra_dirs), root=work)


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
    return junit_observer.classify_junit_xml(
        rc, out, xml_docs, timed_out=timed_out,
        require_classname=True, failure_validator=_is_verified_assertion,
    )


def observe(work: Path, test_cmd: str, timeout: float, env=None, *, changed=(),
            report_dirs: Iterable[str | Path] = (),
            build_cmd: str | None = None, build_timeout: float | None = None) -> CaseRun:
    """Run test_cmd in work with clean report dirs and classify only fresh JUnit XML."""
    merged = {**os.environ, **env} if env else dict(os.environ)
    extra_dirs = junit_observer.resolve_report_dirs(work, merged, report_dirs)
    return junit_observer.observe_with_discovery(
        work, test_cmd, timeout, merged,
        discover_fn=lambda: discover_report_xmls(work, extra_dirs),
        build_cmd=build_cmd, build_timeout=build_timeout,
        require_classname=True, failure_validator=_is_verified_assertion,
    )
