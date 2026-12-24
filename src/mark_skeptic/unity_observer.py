"""First-class Unity test observer (NUnit3 XML + C# compile error fail-closed checks).

Discovers the NUnit3 XML result file via:
  1. Explicit nunit_xml (--nunit-xml) or MARK_SKEPTIC_NUNIT_XML env fallback.
  2. -testResults / --test-results flag parsed from test_cmd (with shell env expansion),
     or -o / --output when test_cmd invokes the Unity CLI `unity test` command.
  3. Fresh NUnit3 <test-run> XML produced during the run in junit_dir or work.

C# compiler errors (error CS####), timeouts, missing/stale/malformed XML, XXE/DTD
declarations, zero tests, skipped/inconclusive/ignored/cancelled cases, fixture
SetUp/TearDown/OneTimeSetUp/OneTimeTearDown/Invalid failures, duplicate case keys,
and rc/result mismatches always fail closed as "incomplete".
"""
from __future__ import annotations

import hashlib
import os
import re
import shlex
import shutil
import tempfile
import time
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path, PurePosixPath

from mark_skeptic import junit_observer, node_observer, scope
from mark_skeptic.evidence import CaseRun
from mark_skeptic.generic_observer import run_build
from mark_skeptic.proc import run

_LIMIT = 8 * 1024 * 1024
_CS_COMPILE_ERROR_RE = re.compile(r"\berror CS\d{4}\b")
_XXE_RE = re.compile(rb"<!(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_SHELL_VAR_RE = re.compile(
    r"\$\{(?P<bname>[A-Za-z_][A-Za-z0-9_]*)(?:(?P<op>:-|-)(?P<default>[^}]*))?\}|\$(?P<sname>[A-Za-z_][A-Za-z0-9_]*)"
)

_UNITY_SKIP_DIRS = frozenset({
    ".git", "Library", "Temp", "Logs", "obj", "bin", "Builds", "UserSettings", ".tmp",
})
_BAD_SITES = frozenset({"SetUp", "TearDown", "OneTimeSetUp", "OneTimeTearDown", "Parent"})
_BAD_CASE_RESULTS = frozenset({"Skipped", "Inconclusive"})
_BAD_CASE_LABELS = frozenset({"Invalid", "Cancelled", "Ignored"})


def _hash_case(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _parse_nonneg_int(val: str | None) -> int | None:
    if val is None:
        return None
    s = val.strip()
    if not s or not s.isdigit():
        return None
    return int(s)


def _expand_shell_vars(raw: str, env: Mapping[str, str]) -> str:
    def repl(match: re.Match[str]) -> str:
        bname = match.group("bname")
        if bname is not None:
            op = match.group("op")
            default = match.group("default") or ""
            if op == ":-":
                val = env.get(bname, "")
                return val if val else default
            if op == "-":
                return env.get(bname, default)
            return env.get(bname, "")
        sname = match.group("sname")
        return env.get(sname, "") if sname else ""

    return _SHELL_VAR_RE.sub(repl, raw)


_LEGACY_RESULT_FLAGS = ("-testresults", "--test-results")
_CLI_DEFAULT_OUTPUT = "test-results.xml"
_CLI_OUTPUT_FLAGS = ("-o", "--output")
_UNITY_CLI_NAMES = frozenset({"unity", "unity.exe"})
_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _flag_value(args: list[str], i: int, flags: tuple[str, ...], *, reject_option_value: bool) -> tuple[bool, str | None, int]:
    """Match args[i] against flags; return (matched, value or None, next index)."""
    tok = args[i]
    low = tok.lower()
    if low in flags:
        nxt = args[i + 1] if i + 1 < len(args) else None
        if reject_option_value and nxt is not None and nxt.startswith("-") and nxt != "-":
            return True, None, i + 1
        return True, nxt, i + 2
    for flag in flags:
        if low.startswith(flag + "="):
            return True, tok.split("=", 1)[1], i + 1
    return False, None, i + 1


_SHELL_SEPARATORS = frozenset({"&&", "||", ";", "|", "&"})
_UNITY_GLOBAL_VALUE_OPTS = frozenset({"--format", "--color", "--proxy"})


def _segment_is_unity_cli_test(args: Sequence[str]) -> bool:
    i = 0
    while i < len(args) and _ASSIGNMENT_RE.match(args[i]):
        i += 1
    if i < len(args) and Path(args[i]).name == "env":
        i += 1
        while i < len(args) and (_ASSIGNMENT_RE.match(args[i]) or args[i].startswith("-")):
            i += 1
    if i >= len(args) or Path(args[i]).name.lower() not in _UNITY_CLI_NAMES:
        return False
    j = i + 1
    while j < len(args):
        tok = args[j]
        low = tok.lower()
        if low in _UNITY_GLOBAL_VALUE_OPTS:
            j += 2
            continue
        if tok.startswith("-"):
            j += 1
            continue
        return low == "test"
    return False


def _is_unity_cli_test(args: Sequence[str]) -> bool:
    """True when any simple command in the shell line invokes the Unity CLI `unity test`."""
    segment: list[str] = []
    for tok in [*args, ";"]:
        if tok in _SHELL_SEPARATORS:
            if _segment_is_unity_cli_test(segment):
                return True
            segment = []
        else:
            segment.append(tok)
    return False


def extract_test_results_path(test_cmd: str, work: Path, env: Mapping[str, str] | None = None) -> Path | None:
    """Parse the NUnit XML result path from test_cmd with env expansion.

    Recognises -testResults / --test-results (Editor style, also with ``=``), and, only for
    Unity CLI `unity test` invocations, -o / --output (also with ``=``). A -o/--output flag
    without a value, or followed by another option, is ignored. An explicit
    -testResults/--test-results path wins over -o/--output.
    """
    if not test_cmd or not test_cmd.strip():
        return None
    try:
        args = shlex.split(test_cmd)
    except ValueError:
        return None
    lookup = os.environ if env is None else env
    cli_flags = _CLI_OUTPUT_FLAGS if _is_unity_cli_test(args) else ()
    legacy_path: str | None = None
    cli_path: str | None = None
    i = 0
    while i < len(args):
        matched, value, nxt = _flag_value(args, i, _LEGACY_RESULT_FLAGS, reject_option_value=False)
        if matched:
            if value is not None:
                legacy_path = value
            i = nxt
            continue
        if cli_flags:
            matched, value, nxt = _flag_value(args, i, cli_flags, reject_option_value=True)
            if matched:
                if value is not None:
                    cli_path = value
                i = nxt
                continue
        i += 1
    raw_path = legacy_path if legacy_path else cli_path
    return _resolve_result_path(raw_path, work, lookup)


def _resolve_result_path(raw_path: str | None, work: Path, lookup: Mapping[str, str]) -> Path | None:
    if not raw_path:
        return None
    expanded = _expand_shell_vars(raw_path.strip(), lookup).strip()
    if not expanded:
        return None
    cand = Path(expanded)
    return (cand if cand.is_absolute() else work / cand).resolve()


def _split_shell_segments(args: Sequence[str]) -> list[list[str]]:
    segments: list[list[str]] = []
    segment: list[str] = []
    for tok in [*args, ";"]:
        if tok in _SHELL_SEPARATORS:
            if segment:
                segments.append(segment)
            segment = []
        else:
            segment.append(tok)
    return segments


def _segment_result_path(segment: Sequence[str]) -> str | None:
    """Result path of one simple command: legacy -testResults, else CLI -o for a `unity test` segment."""
    cli_flags = _CLI_OUTPUT_FLAGS if _segment_is_unity_cli_test(segment) else ()
    legacy_path: str | None = None
    cli_path: str | None = None
    i = 0
    while i < len(segment):
        matched, value, nxt = _flag_value(list(segment), i, _LEGACY_RESULT_FLAGS, reject_option_value=False)
        if matched:
            if value is not None:
                legacy_path = value
            i = nxt
            continue
        if cli_flags:
            matched, value, nxt = _flag_value(list(segment), i, cli_flags, reject_option_value=True)
            if matched:
                if value is not None:
                    cli_path = value
                i = nxt
                continue
        i += 1
    if legacy_path:
        return legacy_path
    if cli_path:
        return cli_path
    if cli_flags:
        return _CLI_DEFAULT_OUTPUT
    return None


def _is_unity_test_segment(seg: Sequence[str]) -> bool:
    return _segment_is_unity_cli_test(seg) or any(tok.lower() == "-runtests" for tok in seg)


def _plan_unity_chain(
    test_cmd: str, work: Path, lookup: Mapping[str, str], targets: tuple[Path, ...],
) -> tuple[list[str], list[tuple[str, Path]], list[str]] | None:
    """Split a '&&'-only command into (prereqs, unity_test_segments, trailing_checks)."""
    chain = node_observer.split_shell_chain(test_cmd)
    if chain is None or len(chain) < 2:
        return None
    prereqs: list[str] = []
    unity_pairs: list[tuple[str, Path]] = []
    trailing: list[str] = []
    for seg_cmd in chain:
        try:
            seg_args = shlex.split(seg_cmd)
        except ValueError:
            return None
        if _is_unity_test_segment(seg_args):
            if trailing:
                return None
            target = _resolve_result_path(_segment_result_path(seg_args), work, lookup)
            if target is None:
                return None
            unity_pairs.append((seg_cmd, target))
        elif unity_pairs:
            trailing.append(seg_cmd)
        else:
            prereqs.append(seg_cmd)
    if tuple(t for _, t in unity_pairs) != targets:
        return None
    return prereqs, unity_pairs, trailing


def extract_test_results_paths(test_cmd: str, work: Path, env: Mapping[str, str] | None = None) -> tuple[Path, ...]:
    """Every NUnit XML result path written by a shell line that runs two or more Unity test commands.

    Returns () unless at least two simple commands in the line are Unity test invocations that each
    name (or default to) a result path, and those paths are distinct. Callers then keep the
    single-path behaviour of extract_test_results_path.
    """
    if not test_cmd or not test_cmd.strip():
        return ()
    try:
        args = shlex.split(test_cmd)
    except ValueError:
        return ()
    lookup = os.environ if env is None else env
    segments = _split_shell_segments(args)
    unity_segments = [seg for seg in segments if _is_unity_test_segment(seg)]
    if len(unity_segments) < 2:
        return ()
    paths: list[Path] = []
    for seg in unity_segments:
        resolved = _resolve_result_path(_segment_result_path(seg), work, lookup)
        if resolved is None or resolved in paths:
            return ()
        paths.append(resolved)
    return tuple(paths)


def _is_under_any(path: Path, roots: Sequence[Path]) -> bool:
    for root in roots:
        try:
            path.relative_to(root)
            return True
        except ValueError:
            continue
    return False


def _safe_floor_ns(target_dir: Path, fallback_work: Path) -> int:
    probe = target_dir
    while True:
        if probe.is_dir():
            try:
                return junit_observer.mtime_floor_ns(probe)
            except OSError:
                break
        if probe.parent == probe:
            break
        probe = probe.parent
    return junit_observer.mtime_floor_ns(fallback_work)


def _snapshot_xmls(roots: Sequence[Path], *, skip_dirs: frozenset[str]) -> dict[Path, tuple[int, int]]:
    snap: dict[Path, tuple[int, int]] = {}
    for base in roots:
        if base.is_symlink() or not base.is_dir():
            continue
        try:
            base_res = base.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        for dirpath, dirnames, filenames in os.walk(base_res, followlinks=False):
            cur = Path(dirpath)
            dirnames[:] = [
                d for d in dirnames
                if d not in skip_dirs and not (cur / d).is_symlink()
            ]
            for name in filenames:
                if not name.lower().endswith(".xml"):
                    continue
                cand = cur / name
                if cand.is_symlink():
                    continue
                try:
                    p = cand.resolve(strict=True)
                    if not p.is_relative_to(base_res):
                        continue
                    st = p.stat()
                except (OSError, RuntimeError):
                    continue
                snap[p] = (st.st_mtime_ns, st.st_size)
    return snap


def _stack_matches_changed(stack: str, changed: Iterable[str]) -> bool:
    if not stack:
        return False
    stack_norm = stack.replace("\\", "/")
    prod_paths = [
        scope.normalize(p) for p in changed
        if p and not scope.is_unity_test_path(p)
    ]
    if not prod_paths:
        return False
    basename_counts: dict[str, int] = {}
    stem_counts: dict[str, int] = {}
    for p in prod_paths:
        pp = PurePosixPath(p)
        basename_counts[pp.name] = basename_counts.get(pp.name, 0) + 1
        stem_counts[pp.stem] = stem_counts.get(pp.stem, 0) + 1
    for norm_p in prod_paths:
        if norm_p in stack_norm:
            return True
        pp = PurePosixPath(norm_p)
        if (
            basename_counts.get(pp.name, 0) == 1
            and pp.name
            and re.search(rf"(?<![A-Za-z0-9_.-]){re.escape(pp.name)}(?![A-Za-z0-9_.-])", stack_norm)
        ):
            return True
        if (
            stem_counts.get(pp.stem, 0) == 1
            and len(pp.stem) >= 2
            and re.search(rf"\b(?:[A-Za-z0-9_]+\.)*{re.escape(pp.stem)}\.[A-Za-z_][A-Za-z0-9_<>]*\s*\(", stack_norm)
        ):
            return True
    return False


def classify_nunit_xml(rc: int, out: str, xml_docs: Sequence[tuple[str, bytes]], *,
                       changed: Iterable[str] = (), timed_out: bool = False) -> CaseRun:
    """Strictly classify a Unity NUnit3 XML test run into a CaseRun."""
    invalid = CaseRun(rc, out, "incomplete")
    if timed_out or rc < 0 or rc in (124, 126, 127) or rc > 125:
        return invalid
    if _CS_COMPILE_ERROR_RE.search(out or ""):
        return invalid
    if not xml_docs:
        return invalid
    total_bytes = sum(len(data) for _, data in xml_docs)
    if total_bytes == 0 or total_bytes > _LIMIT:
        return invalid

    seen_keys: set[str] = set()
    doc_keys: list[set[str]] = []
    passed = assertion_failures = runtime_errors = prod_errors = 0

    for _, data in xml_docs:
        if not data or _XXE_RE.search(data):
            return invalid
        try:
            root = ET.fromstring(data)
        except ET.ParseError:
            return invalid
        if root.tag != "test-run":
            return invalid

        root_result = (root.attrib.get("result") or "").strip()
        if root_result in _BAD_CASE_RESULTS:
            return invalid

        for attr in ("skipped", "inconclusive"):
            if attr in root.attrib:
                val = _parse_nonneg_int(root.attrib.get(attr))
                if val is None or val > 0:
                    return invalid

        for suite in root.iter("test-suite"):
            suite_result = (suite.attrib.get("result") or "").strip()
            suite_site = (suite.attrib.get("site") or "").strip()
            suite_label = (suite.attrib.get("label") or "").strip()
            if suite_result in _BAD_CASE_RESULTS:
                return invalid
            if suite_result == "Failed":
                if suite_site in _BAD_SITES or suite_label == "Invalid":
                    return invalid
                if suite_label == "Error":
                    child_cases = list(suite.iter("test-case"))
                    if suite_site != "Child" or not child_cases:
                        return invalid

        doc_passed = doc_failed = 0
        current_doc_keys: set[str] = set()
        doc_keys.append(current_doc_keys)
        for tc in root.iter("test-case"):
            fullname = (tc.attrib.get("fullname") or "").strip()
            classname = (tc.attrib.get("classname") or "").strip()
            name = (tc.attrib.get("name") or "").strip()
            key = fullname or (f"{classname}.{name}" if classname and name else name)
            if not key:
                return invalid
            if key in seen_keys:
                if key in current_doc_keys:
                    return invalid
                # Same test name reported by another suite run (e.g. EditMode and PlayMode
                # both list an EditMode fixture): keep it as a distinct case.
                key = f"{key} [{len(doc_keys)}]"
                if key in seen_keys:
                    return invalid
            seen_keys.add(key)
            current_doc_keys.add(key.split(" [")[0] if key.endswith("]") else key)

            tc_result = (tc.attrib.get("result") or "").strip()
            tc_label = (tc.attrib.get("label") or "").strip()
            tc_site = (tc.attrib.get("site") or "").strip()
            if tc_result in _BAD_CASE_RESULTS or tc_label in _BAD_CASE_LABELS or tc_site in _BAD_SITES:
                return invalid
            if tc_result == "Passed":
                passed += 1
                doc_passed += 1
            elif tc_result == "Failed":
                doc_failed += 1
                if tc_label == "Error":
                    runtime_errors += 1
                    stacks = [el.text or "" for el in tc.iter("stack-trace")]
                    if _stack_matches_changed("\n".join(stacks), changed):
                        prod_errors += 1
                else:
                    assertion_failures += 1
            else:
                return invalid

        doc_total = doc_passed + doc_failed
        if doc_total == 0:
            return invalid
        for attr, actual in (("total", doc_total), ("passed", doc_passed), ("failed", doc_failed)):
            if attr in root.attrib:
                declared = _parse_nonneg_int(root.attrib.get(attr))
                if declared is None or declared != actual:
                    return invalid

    if not seen_keys:
        return invalid

    hashed = frozenset(_hash_case(k) for k in seen_keys)
    total_failed = assertion_failures + runtime_errors
    if rc == 0:
        if total_failed == 0 and passed > 0:
            return CaseRun(0, out, "pass", hashed)
        return invalid
    if total_failed == 0:
        return invalid
    if assertion_failures > 0:
        return CaseRun(rc, out, "assertion", hashed)
    if prod_errors > 0:
        return CaseRun(rc, out, "production", hashed)
    return CaseRun(rc, out, "callfail", hashed)


def _resolve_explicit_target(work: Path, test_cmd: str, env: Mapping[str, str],
                             nunit_xml: str | None) -> Path | None:
    raw = (nunit_xml or "").strip() or env.get("MARK_SKEPTIC_NUNIT_XML", "").strip()
    if raw:
        expanded = _expand_shell_vars(raw, env).strip()
        if expanded:
            cand = Path(expanded)
            return (cand if cand.is_absolute() else work / cand).resolve()
    return extract_test_results_path(test_cmd, work, env)


def observe(work: Path, test_cmd: str, timeout: float, env=None, *, changed=(),
            build_cmd: str | None = None, build_timeout: float | None = None,
            nunit_xml: str | None = None, junit_dir: str | None = None) -> CaseRun:
    """Optionally build, run a Unity test command, and strictly classify fresh NUnit3 XML."""
    if not test_cmd or not test_cmd.strip():
        return CaseRun(127, "", "unsupported")
    merged = {**os.environ, **env} if env else dict(os.environ)
    if build_cmd and build_cmd.strip():
        btimeout = timeout if build_timeout is None else build_timeout
        failed = run_build(work, build_cmd, btimeout, merged)
        if failed is not None:
            return failed

    work_resolved = work.resolve()
    safe_clean_roots = [work_resolved, Path(tempfile.gettempdir()).resolve()]
    tmpdir_env = merged.get("TMPDIR", "").strip()
    if tmpdir_env:
        safe_clean_roots.append(Path(tmpdir_env).resolve())

    explicit_target = _resolve_explicit_target(work_resolved, test_cmd, merged, nunit_xml)
    multi_targets: tuple[Path, ...] = ()
    if not (nunit_xml or "").strip() and not merged.get("MARK_SKEPTIC_NUNIT_XML", "").strip():
        multi_targets = extract_test_results_paths(test_cmd, work_resolved, merged)
    if len(multi_targets) >= 2:
        return _observe_multi(
            work, test_cmd, timeout, merged, multi_targets, work_resolved, safe_clean_roots,
            changed=changed, build_cmd=None,
        )
    pre_stat: tuple[int, int] | None = None
    pre_snap: dict[Path, tuple[int, int]] = {}
    search_roots: tuple[Path, ...] = ()
    explicit_junit_dirs = False

    if explicit_target is not None:
        if not explicit_target.is_symlink() and explicit_target.is_file() and _is_under_any(explicit_target, safe_clean_roots):
            try:
                explicit_target.unlink(missing_ok=True)
            except OSError:
                pass
        if explicit_target.is_file():
            try:
                st = explicit_target.stat()
                pre_stat = (st.st_mtime_ns, st.st_size)
            except OSError:
                pre_stat = None
        floor_ns = _safe_floor_ns(explicit_target.parent, work_resolved)
    else:
        jdirs = junit_observer.resolve_report_dirs(
            work_resolved, merged, (junit_dir,) if junit_dir else (), env_fallback_only=True,
        )
        if jdirs:
            search_roots = jdirs
            explicit_junit_dirs = True
        else:
            search_roots = (work_resolved,)
        pre_snap = _snapshot_xmls(search_roots, skip_dirs=_UNITY_SKIP_DIRS)
        floor_ns = junit_observer.mtime_floor_ns(work_resolved)

    shell = shutil.which("bash") or "sh"
    proc = run([shell, "-c", test_cmd], cwd=work, timeout=timeout, env=merged)
    if proc.timed_out or _CS_COMPILE_ERROR_RE.search(proc.out):
        return CaseRun(proc.rc, proc.out, "incomplete")
    if proc.rc < 0 or proc.rc in (124, 126, 127) or proc.rc > 125:
        return CaseRun(proc.rc, proc.out, "incomplete")

    xml_docs: list[tuple[str, bytes]] = []
    total_bytes = 0
    if explicit_target is not None:
        if explicit_target.is_symlink() or not explicit_target.is_file():
            return CaseRun(proc.rc, proc.out, "incomplete")
        try:
            st = explicit_target.stat()
            if st.st_mtime_ns < floor_ns:
                return CaseRun(proc.rc, proc.out, "incomplete")
            if pre_stat is not None and (st.st_mtime_ns, st.st_size) == pre_stat:
                return CaseRun(proc.rc, proc.out, "incomplete")
            with explicit_target.open("rb") as fh:
                data = fh.read(_LIMIT + 1)
        except OSError:
            return CaseRun(proc.rc, proc.out, "incomplete")
        if len(data) > _LIMIT:
            return CaseRun(proc.rc, proc.out, "incomplete")
        xml_docs.append((explicit_target.name, data))
    else:
        post_snap = _snapshot_xmls(search_roots, skip_dirs=_UNITY_SKIP_DIRS)
        for xml_path in sorted(post_snap):
            mtime_ns, size = post_snap[xml_path]
            if mtime_ns < floor_ns or pre_snap.get(xml_path) == (mtime_ns, size):
                continue
            if size > _LIMIT:
                return CaseRun(proc.rc, proc.out, "incomplete")
            try:
                with xml_path.open("rb") as fh:
                    data = fh.read(_LIMIT - total_bytes + 1)
            except OSError:
                continue
            if not explicit_junit_dirs and b"<test-run" not in data:
                continue
            total_bytes += len(data)
            if total_bytes > _LIMIT:
                return CaseRun(proc.rc, proc.out, "incomplete")
            xml_docs.append((xml_path.name, data))

    if not xml_docs:
        return CaseRun(proc.rc, proc.out, "incomplete")
    return classify_nunit_xml(proc.rc, proc.out, xml_docs, changed=changed, timed_out=proc.timed_out)


def _read_fresh_xml(target: Path, floor_ns: int, safe_clean_roots: Sequence[Path]) -> bytes | None:
    if target.is_symlink() or not target.is_file():
        return None
    try:
        st = target.stat()
        if st.st_mtime_ns < floor_ns:
            return None
        with target.open("rb") as fh:
            data = fh.read(_LIMIT + 1)
    except OSError:
        return None
    if len(data) > _LIMIT:
        return None
    return data


def _read_target_xml(target: Path, floor_ns: int, pre_stats: Mapping[Path, tuple[int, int]],
                     safe_clean_roots: Sequence[Path]) -> bytes | None:
    data = _read_fresh_xml(target, floor_ns, safe_clean_roots)
    if data is None:
        return None
    try:
        st = target.stat()
    except OSError:
        return None
    if pre_stats.get(target) == (st.st_mtime_ns, st.st_size):
        return None
    return data


def _run_aux_segments(work: Path, shell: str, segments: Sequence[str], deadline: float,
                      merged: dict[str, str], outputs: list[str]) -> CaseRun | None:
    for seg_cmd in segments:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return CaseRun(124, "\n".join(outputs), "incomplete")
        proc = run([shell, "-c", seg_cmd], cwd=work, timeout=remaining, env=merged)
        if proc.out:
            outputs.append(proc.out)
        if proc.timed_out or proc.rc != 0:
            return CaseRun(proc.rc, "\n".join(outputs), "incomplete")
    return None


def _run_unity_chain(
    work: Path, shell: str, plan: tuple[list[str], list[tuple[str, Path]], list[str]],
    timeout: float, merged: dict[str, str], floor_ns: int,
    pre_stats: Mapping[Path, tuple[int, int]], safe_clean_roots: Sequence[Path], *,
    changed=(),
) -> CaseRun:
    prereqs, unity_pairs, trailing = plan
    deadline = time.monotonic() + timeout
    outputs: list[str] = []

    failed = _run_aux_segments(work, shell, prereqs, deadline, merged, outputs)
    if failed is not None:
        return failed

    overall_rc = 0
    xml_docs: list[tuple[str, bytes]] = []
    for seg_cmd, target in unity_pairs:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return CaseRun(124, "\n".join(outputs), "incomplete")
        proc = run([shell, "-c", seg_cmd], cwd=work, timeout=remaining, env=merged)
        if proc.out:
            outputs.append(proc.out)
        data = _read_target_xml(target, floor_ns, pre_stats, safe_clean_roots)
        if data is None:
            return CaseRun(proc.rc, "\n".join(outputs), "incomplete")
        seg_res = classify_nunit_xml(
            proc.rc, proc.out, [(target.name, data)], changed=changed, timed_out=proc.timed_out,
        )
        if seg_res.outcome == "incomplete":
            return CaseRun(proc.rc, "\n".join(outputs), "incomplete")
        xml_docs.append((target.name, data))
        if proc.rc != 0 and overall_rc == 0:
            overall_rc = proc.rc

    if overall_rc == 0:
        failed = _run_aux_segments(work, shell, trailing, deadline, merged, outputs)
        if failed is not None:
            return failed

    return classify_nunit_xml(overall_rc, "\n".join(outputs), xml_docs, changed=changed, timed_out=False)


def _observe_multi(work: Path, test_cmd: str, timeout: float, merged: dict[str, str],
                   targets: tuple[Path, ...], work_resolved: Path, safe_clean_roots: list[Path], *,
                   changed=(), build_cmd: str | None = None) -> CaseRun:
    """Run a shell line with several Unity test commands and classify every result file together.

    Each named result file is removed before the run (when it sits under the work tree or temp
    dirs) so a stale report cannot stand in for a suite that did not run. For `&&`-chained
    Unity test suites, every Unity test segment runs even if an earlier suite fails tests, so
    reverted and mutated runs report the full combined case set for red-first and mutation checks
    while each segment's exit code and fresh report are still validated fail-closed.
    """
    pre_stats: dict[Path, tuple[int, int]] = {}
    for target in targets:
        if not target.is_symlink() and target.is_file() and _is_under_any(target, safe_clean_roots):
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass
        if target.is_file():
            try:
                st = target.stat()
                pre_stats[target] = (st.st_mtime_ns, st.st_size)
            except OSError:
                pass
    floor_ns = min(_safe_floor_ns(t.parent, work_resolved) for t in targets)

    shell = shutil.which("bash") or "sh"
    plan = _plan_unity_chain(test_cmd, work_resolved, merged, targets)
    if plan is not None:
        return _run_unity_chain(
            work, shell, plan, timeout, merged, floor_ns, pre_stats, safe_clean_roots,
            changed=changed,
        )

    proc = run([shell, "-c", test_cmd], cwd=work, timeout=timeout, env=merged)
    if proc.timed_out or _CS_COMPILE_ERROR_RE.search(proc.out):
        return CaseRun(proc.rc, proc.out, "incomplete")
    if proc.rc < 0 or proc.rc in (124, 126, 127) or proc.rc > 125:
        return CaseRun(proc.rc, proc.out, "incomplete")

    xml_docs: list[tuple[str, bytes]] = []
    missing = 0
    for target in targets:
        data = _read_target_xml(target, floor_ns, pre_stats, safe_clean_roots)
        if data is None:
            missing += 1
            continue
        xml_docs.append((target.name, data))
    if not xml_docs:
        return CaseRun(proc.rc, proc.out, "incomplete")
    if proc.rc == 0 and missing:
        return CaseRun(proc.rc, proc.out, "incomplete")
    return classify_nunit_xml(proc.rc, proc.out, xml_docs, changed=changed, timed_out=proc.timed_out)
