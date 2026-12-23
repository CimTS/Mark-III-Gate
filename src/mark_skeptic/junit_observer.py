"""Shared JUnit XML observer engine for --runner junit and --runner java.

Before each test command runs, stale JUnit XML reports in the configured report directories are
deleted and a filesystem mtime floor is recorded. Only fresh, well-formed, internally consistent
JUnit XML reports written by that invocation are accepted. Missing report directories, stale or
malformed XML, zero executed cases, all-skipped runs, <error> elements, count mismatches without
same-run corroboration, and rc/count mismatches fail closed as "incomplete".
"""
from __future__ import annotations

import os
import re
import shutil
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from mark_skeptic.evidence import CaseRun, SubtestCounts
from mark_skeptic.generic_observer import run_build
from mark_skeptic.proc import run

_LIMIT = 8 * 1024 * 1024
_SKIP_DIRS = frozenset({".git", ".tmp"})
_XXE_RE = re.compile(rb"<!(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_NATIVE_PYTEST_GUIDANCE = (
    "XML alone cannot distinguish subtests from missing testcases — "
    "use native pytest (--runner pytest without --junit-dir) for pytest subtests"
)


@dataclass(frozen=True)
class JUnitCorroboration:
    """Trustworthy same-run observer corroboration required to reconcile JUnit subtest totals."""
    parent_cases: frozenset[str]
    subtests: SubtestCounts = field(default_factory=SubtestCounts)


def resolve_report_dirs(work: Path, env: dict[str, str] | None,
                        report_dirs: Iterable[str | Path] = (), *,
                        env_fallback_only: bool = False) -> tuple[Path, ...]:
    """Resolve repo-contained JUnit XML report directories (blocking traversal outside work)."""
    root = work.resolve()
    raw: list[str | Path] = [item for item in report_dirs if str(item).strip()]
    if not env_fallback_only or not raw:
        env_dir = (env or os.environ).get("MARK_SKEPTIC_JUNIT_DIR", "").strip()
        if env_dir:
            raw.append(env_dir)
    out: list[Path] = []
    seen: set[Path] = set()
    for item in raw:
        p = Path(item)
        cand = (p if p.is_absolute() else root / p).resolve()
        try:
            cand.relative_to(root)
        except ValueError:
            continue
        if cand not in seen:
            seen.add(cand)
            out.append(cand)
    return tuple(out)


def discover_xmls_in_dirs(dirs: Iterable[Path], *, root: Path | None = None) -> list[Path]:
    """Locate non-symlink .xml files inside existing directories in dirs."""
    allowed_root = root.resolve() if root is not None else None
    found: set[Path] = set()
    for base in dirs:
        if base.is_symlink() or not base.is_dir():
            continue
        try:
            base_res = base.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        eff_root = allowed_root if allowed_root is not None else base_res
        if not base_res.is_relative_to(eff_root):
            continue
        for dirpath, dirnames, filenames in os.walk(base_res, followlinks=False):
            cur = Path(dirpath)
            dirnames[:] = [
                d for d in dirnames
                if d not in _SKIP_DIRS and not (cur / d).is_symlink()
            ]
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
                if resolved.is_relative_to(eff_root) and resolved.is_file():
                    found.add(resolved)
    return sorted(found)


def clean_xmls(paths: Iterable[Path], *, root: Path | None = None) -> None:
    """Remove pre-existing non-symlink JUnit XML reports before launching a test command."""
    allowed_root = root.resolve() if root is not None else None
    for xml_path in paths:
        if xml_path.is_symlink():
            continue
        if allowed_root is not None:
            try:
                if not xml_path.resolve(strict=False).is_relative_to(allowed_root):
                    continue
            except (OSError, RuntimeError):
                continue
        try:
            xml_path.unlink(missing_ok=True)
        except OSError:
            pass


def mtime_floor_ns(work: Path) -> int:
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
    if not s.isdecimal():
        return None
    try:
        return int(s)
    except ValueError:
        return None  # Exceeds the interpreter's integer conversion limit.


def counts_match(element: ET.Element, **observed: int) -> bool:
    """Check every supplied counter against observations at the same XML level."""
    return all(key not in element.attrib or _parse_nonneg_int(element.get(key)) == value
               for key, value in observed.items())


def _count_mismatch_detail(element: ET.Element, **observed: int) -> str:
    """Return a clear diagnostic when declared XML counters disagree with observed elements."""
    for key, expected in observed.items():
        if key not in element.attrib:
            continue
        raw = element.get(key)
        parsed = _parse_nonneg_int(raw)
        if parsed != expected:
            noun = "testcase(s)" if key == "tests" else key
            base = f"JUnit XML count mismatch: declared {key}={raw}, observed {expected} {noun}"
            if key == "tests" and parsed is not None and parsed > expected:
                return f"{base}; {_NATIVE_PYTEST_GUIDANCE}"
            return base
    return ""


def classify_junit_xml(rc: int, out: str, xml_docs: Sequence[tuple[str, bytes]], *,
                       timed_out: bool = False,
                       require_classname: bool = False,
                       failure_validator: Callable[[str, ET.Element], bool] | None = None,
                       corroboration: JUnitCorroboration | None = None) -> CaseRun:
    """Strictly classify a completed test invocation from fresh JUnit XML bytes."""
    invalid = CaseRun(rc, out, "incomplete")
    if timed_out or rc < 0 or rc in (124, 126, 127) or rc > 125:
        return invalid
    if not xml_docs:
        return invalid
    total_bytes = sum(len(data) for _, data in xml_docs)
    if total_bytes == 0 or total_bytes > _LIMIT:
        return invalid
    if corroboration is not None and (
        not isinstance(corroboration, JUnitCorroboration)
        or not corroboration.parent_cases
        or corroboration.subtests.passed < 0
        or corroboration.subtests.failed < 0
        or corroboration.subtests.skipped < 0
    ):
        return invalid

    all_cases: set[str] = set()
    executed_cases: set[str] = set()
    passed = failed = errored = skipped = non_assertion = 0

    for _, data in xml_docs:
        if not data or _XXE_RE.search(data):
            return invalid
        try:
            root = ET.fromstring(data)
        except (ET.ParseError, LookupError, ValueError):
            return invalid
        if root.tag == "testsuite":
            suites = [root]
        elif root.tag == "testsuites":
            suites = [child for child in root if child.tag == "testsuite"]
            if not suites:
                return invalid
        else:
            return invalid

        reconcile = corroboration is not None and len(xml_docs) == 1 and len(suites) == 1
        sub_counts = corroboration.subtests if reconcile else SubtestCounts()

        # Each document can have a separate aggregate, even in a multi-file run.
        prior_cases, prior_failures, prior_errors, prior_skips = len(all_cases), failed, errored, skipped
        for suite in suites:
            suite_name = (suite.attrib.get("name") or "").strip()
            tcs = [child for child in suite if child.tag == "testcase"]
            suite_failures = suite_errors = suite_skipped = 0
            for tc in tcs:
                classname = (tc.attrib.get("classname") or "").strip()
                name = (tc.attrib.get("name") or "").strip()
                if not name or (require_classname and not classname):
                    return invalid
                prefix = classname or suite_name
                case_id = f"{prefix}#{name}" if prefix else name
                if case_id in all_cases:
                    return CaseRun(rc, out, "incomplete", detail=f"JUnit XML duplicate testcase: {case_id}")
                all_cases.add(case_id)

                skipped_els = [c for c in tc if c.tag == "skipped"]
                error_els = [c for c in tc if c.tag == "error"]
                failure_els = [c for c in tc if c.tag == "failure"]
                status = tc.get("status", "").strip().lower()
                if status in ("timeout", "error", "aborted") or (status in ("fail", "failed") and not failure_els):
                    return invalid
                if status in ("skipped", "notrun", "disabled") and not skipped_els:
                    return invalid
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
                    if failure_validator is not None and not all(failure_validator(name, el) for el in failure_els):
                        non_assertion += 1
                    continue
                passed += 1

            mismatch = _count_mismatch_detail(
                suite,
                tests=len(tcs) + sub_counts.total,
                failures=suite_failures + sub_counts.failed,
                errors=suite_errors,
                skipped=suite_skipped + sub_counts.skipped,
            )
            if mismatch:
                return CaseRun(rc, out, "incomplete", detail=mismatch)
        if root.tag == "testsuites":
            root_mismatch = _count_mismatch_detail(
                root,
                tests=(len(all_cases) - prior_cases) + sub_counts.total,
                failures=(failed - prior_failures) + sub_counts.failed,
                errors=errored - prior_errors,
                skipped=(skipped - prior_skips) + sub_counts.skipped,
            )
            if root_mismatch:
                return CaseRun(rc, out, "incomplete", detail=root_mismatch)

    if corroboration is not None and all_cases != corroboration.parent_cases:
        return CaseRun(
            rc, out, "incomplete",
            detail=(f"JUnit XML parent set mismatch: expected {len(corroboration.parent_cases)} "
                    f"corroborated parent(s), observed {len(all_cases)}"),
        )

    total = passed + failed + errored + skipped
    executed = passed + failed + errored
    if total == 0 or executed == 0:
        return invalid
    if errored > 0 or non_assertion > 0:
        return invalid
    reported_subtests = corroboration.subtests if corroboration is not None else SubtestCounts()
    if rc == 0:
        if failed == 0 and passed > 0:
            return CaseRun(0, out, "pass", frozenset(executed_cases), subtests=reported_subtests)
        return invalid
    if failed > 0:
        return CaseRun(rc, out, "assertion", frozenset(executed_cases), subtests=reported_subtests)
    return invalid


def observe_with_discovery(work: Path, test_cmd: str, timeout: float, env=None, *,
                           discover_fn: Callable[[], list[Path]],
                           build_cmd: str | None = None,
                           build_timeout: float | None = None,
                           require_classname: bool = False,
                           failure_validator: Callable[[str, ET.Element], bool] | None = None,
                           corroboration: JUnitCorroboration | None = None) -> CaseRun:
    """Clean reports, optionally build, run test_cmd, and classify only fresh JUnit XML."""
    if not test_cmd or not test_cmd.strip():
        return CaseRun(127, "", "unsupported")
    work_res = work.resolve()
    merged = {**os.environ, **env} if env else dict(os.environ)
    clean_xmls(discover_fn(), root=work_res)
    if build_cmd and build_cmd.strip():
        btimeout = timeout if build_timeout is None else build_timeout
        failed = run_build(work, build_cmd, btimeout, merged)
        if failed is not None:
            return failed
        clean_xmls(discover_fn(), root=work_res)
    floor_ns = mtime_floor_ns(work)

    shell = shutil.which("bash") or "sh"
    proc = run([shell, "-c", test_cmd], cwd=work, timeout=timeout, env=merged)
    if proc.timed_out or proc.rc < 0 or proc.rc in (124, 126, 127) or proc.rc > 125:
        return CaseRun(proc.rc, proc.out, "incomplete")

    xml_paths = discover_fn()
    if not xml_paths:
        return CaseRun(proc.rc, proc.out, "incomplete")

    xml_docs: list[tuple[str, bytes]] = []
    total_bytes = 0
    for xml_path in xml_paths:
        if xml_path.is_symlink():
            return CaseRun(proc.rc, proc.out, "incomplete")
        try:
            resolved = xml_path.resolve(strict=True)
            if not resolved.is_relative_to(work_res):
                return CaseRun(proc.rc, proc.out, "incomplete")
            st = resolved.stat()
            if st.st_mtime_ns < floor_ns:
                return CaseRun(proc.rc, proc.out, "incomplete")
            with resolved.open("rb") as fh:
                data = fh.read(_LIMIT - total_bytes + 1)
        except (OSError, RuntimeError):
            return CaseRun(proc.rc, proc.out, "incomplete")
        total_bytes += len(data)
        if total_bytes > _LIMIT:
            return CaseRun(proc.rc, proc.out, "incomplete")
        xml_docs.append((xml_path.name, data))

    return classify_junit_xml(proc.rc, proc.out, xml_docs, timed_out=proc.timed_out,
                              require_classname=require_classname, failure_validator=failure_validator,
                              corroboration=corroboration)


def observe(work: Path, test_cmd: str, timeout: float, env=None, *, changed=(),
            junit_dir: str | Path | None = None, report_dirs: Iterable[str | Path] = (),
            build_cmd: str | None = None, build_timeout: float | None = None,
            corroboration: JUnitCorroboration | None = None) -> CaseRun:
    """Run test_cmd and classify fresh JUnit XML strictly from junit_dir / MARK_SKEPTIC_JUNIT_DIR."""
    if not test_cmd or not test_cmd.strip():
        return CaseRun(127, "", "unsupported")
    merged = {**os.environ, **env} if env else dict(os.environ)
    explicit: list[str | Path] = []
    if junit_dir is not None and str(junit_dir).strip():
        explicit.append(junit_dir)
    explicit.extend(report_dirs)
    dirs = resolve_report_dirs(work, merged, explicit, env_fallback_only=True)
    if not dirs:
        return CaseRun(127, "", "incomplete")
    return observe_with_discovery(
        work, test_cmd, timeout, merged,
        discover_fn=lambda: discover_xmls_in_dirs(dirs, root=work),
        build_cmd=build_cmd, build_timeout=build_timeout,
        require_classname=False, failure_validator=None,
        corroboration=corroboration,
    )
