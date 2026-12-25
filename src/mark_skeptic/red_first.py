"""Red-first: with the production fix reverted the tests must fail; restored, they must pass."""
from __future__ import annotations

import re
from pathlib import Path

from mark_skeptic.evidence import observe
from mark_skeptic.models import RedFirstResult
from mark_skeptic.proc import git
from mark_skeptic.sandbox import clean_excludes, with_node_bin_path
from mark_skeptic.scope import is_test_file

TEST_TIMEOUT = 600
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")
_HOST_PATH_RE = re.compile(r"/(?:home|Users|tmp|var/folders)/[^\s'\":,)\]]+")
_NOISE_RE = re.compile(
    r"Remote Debugger: Unable to connect"
    r"|remote port number must be between"
    r"|Could not create (?:directory|editor config directory)",
    re.IGNORECASE,
)
_PRIMARY_ERR_RE = re.compile(
    r"SCRIPT ERROR:|ImportError:|ModuleNotFoundError:|AttributeError:|NameError:"
    r"|SyntaxError:|TypeError:|ReferenceError:|KeyError:|IndexError:|ValueError:"
    r"|ZeroDivisionError:|FileNotFoundError:|RuntimeError:|LookupError:"
    r"|Error \[ERR_[A-Z_]+\]:|Cannot find (?:module|package)"
    r"|error CS\d+:|error\[E\d+\]:"
)
_FALLBACK_ERR_RE = re.compile(r"\b(?:ERROR:|Error:|FAILED:|cannot find\b|undefined:)")


def _first_error_line(raw: str) -> str:
    for line in raw.splitlines():
        text = " ".join(line.split())
        if text and text not in ("|-", "|", ">-", ">"):
            return text
    return ""


def _tap_error_hint(clean: str) -> str:
    """Extract a 1-line non-assertion error cause from Node TAP v13 output, or '' if none."""
    first = next((ln.strip() for ln in clean.splitlines() if ln.strip()), "")
    if first != "TAP version 13":
        return ""
    from mark_skeptic import node_observer
    parsed = node_observer.parse_tap(clean)
    if parsed is None:
        return ""
    points, _summary = parsed
    fallback = ""
    for p in node_observer._leaves(points):
        if p.ok or p.directive in ("SKIP", "TODO"):
            continue
        name = p.fields.get("name", "").strip()
        code = p.fields.get("code", "").strip()
        if name == "AssertionError" or code == "ERR_ASSERTION":
            continue
        err = _first_error_line(p.fields.get("error", ""))
        if err == "test failed":
            err = ""
        if name and err:
            cause = f"{name}: {err}"
        elif name:
            cause = name
        elif err:
            cause = err
        else:
            continue
        if (node_observer._LOAD_ERRORS.search(name) or node_observer._LOAD_ERRORS.search(code)
                or node_observer._LOAD_ERRORS.search(err)):
            return cause
        if not fallback:
            fallback = cause
    return fallback


_PYTEST_FAILED_RE = re.compile(r"^FAILED\s+(\S+::\S+?)(?:\s+-\s+(.*))?$")
_PYTEST_LOC_RE = re.compile(r"^(\S+\.py):(\d+):\s+(?!AssertionError\b)[A-Za-z_]\w*(?:Error|Exception)\b")
_FILE_LINE_RE = re.compile(r"(?<![\w/])((?:<path>|/)?[\w.\-/]*\w\.[A-Za-z]\w{0,9}):(\d+)\b")
_TAP_NOT_OK_RE = re.compile(r"^\s*not ok\s+\d+\s*(?:-\s*)?(.*?)(?:\s+#\s*(?:SKIP|TODO)\b.*)?$")
_TAP_LOCATION_RE = re.compile(r"^\s*location:\s*'([^']+)'")


def _tap_failed_name(clean: str, cause: str) -> str:
    """Name of the failing Node TAP leaf that produced the TAP cause, or ''."""
    from mark_skeptic import node_observer
    parsed = node_observer.parse_tap(clean)
    if parsed is None:
        return ""
    points, _summary = parsed
    fallback = ""
    for p in node_observer._leaves(points):
        if p.ok or p.directive in ("SKIP", "TODO"):
            continue
        name = p.fields.get("name", "").strip()
        code = p.fields.get("code", "").strip()
        if name == "AssertionError" or code == "ERR_ASSERTION":
            continue
        err = _first_error_line(p.fields.get("error", ""))
        if err == "test failed":
            err = ""
        if name and err:
            leaf_cause = f"{name}: {err}"
        else:
            leaf_cause = name or err
        if not leaf_cause:
            continue
        desc = " ".join(p.desc.split())
        if leaf_cause == cause:
            return desc
        if not fallback:
            fallback = desc
    return fallback


def _failure_location(clean: str, cause: str, from_tap: bool) -> str:
    """Failing test node or file:line from reverted output, or '' if none is recognizable."""
    lines = clean.splitlines()
    if from_tap:
        name = _tap_failed_name(clean, cause)
        if name:
            return name
    for raw in lines:
        m = _PYTEST_FAILED_RE.match(raw.strip())
        if m:
            return m.group(1)
    for raw in lines:
        m = _PYTEST_LOC_RE.match(raw.strip())
        if m:
            return f"{m.group(1)}:{m.group(2)}"
    for raw in lines:
        m = _TAP_LOCATION_RE.match(raw)
        if m:
            return m.group(1)
    for raw in lines:
        line = raw.strip()
        if not line or _NOISE_RE.search(line):
            continue
        m = _TAP_NOT_OK_RE.match(raw)
        if m and m.group(1).strip():
            return " ".join(m.group(1).split())
    for raw in lines:
        line = raw.strip()
        if not line or _NOISE_RE.search(line) or line.startswith(("FAILED", "E ")):
            continue
        m = _FILE_LINE_RE.search(line)
        if m:
            return f"{m.group(1)}:{m.group(2)}"
    return ""


def _failed_summary_detail(clean: str) -> str:
    """Text after ' - ' on the first pytest 'FAILED <nodeid> - <detail>' summary line, or ''."""
    for raw in clean.splitlines():
        m = _PYTEST_FAILED_RE.match(raw.strip())
        if m and m.group(2) and m.group(2).strip():
            return " ".join(raw.strip().split())
    return ""


def _reverted_error_hint(out: str, limit: int = 180) -> str:
    """Extract a sanitized 1-line error cause from reverted test output, or '' if none.

    The cause keeps the exception line it always reported and adds the failing test node or
    file:line when the output names one, so a callfail finding says which test threw.
    """
    if not out:
        return ""
    clean = _HOST_PATH_RE.sub("<path>", _ANSI_RE.sub("", out))
    tap_chosen = _tap_error_hint(clean)
    chosen = tap_chosen
    if not chosen:
        fallback = ""
        for raw in clean.splitlines():
            line = " ".join(raw.split())
            if not line or _NOISE_RE.search(line):
                continue
            if _PRIMARY_ERR_RE.search(line):
                chosen = line
                break
            if not fallback and _FALLBACK_ERR_RE.search(line):
                fallback = line
        else:
            chosen = fallback
    if not chosen:
        chosen = _failed_summary_detail(clean)
    # Only enrich a cause that already exists: an empty hint stays empty, so assertion-only
    # failures and plain output keep reporting no cause.
    location = _failure_location(clean, chosen, bool(tap_chosen)) if chosen else ""
    if location and location not in chosen:
        chosen = f"{chosen} (at {location})" if chosen else f"at {location}"
    if not chosen:
        return ""
    chosen = _HOST_PATH_RE.sub("<path>", chosen)
    if len(chosen) > limit:
        return chosen[: limit - 3] + "..."
    return chosen


_PYTEST_ASSERT_LOC_RE = re.compile(r"^((?:<path>|\S+\.py)):(\d+):\s+AssertionError\b")
_PYTEST_ASSERT_EXC_RE = re.compile(r"^E\s+(AssertionError(?::.*)?)$")


def _assertion_callfail_hint(out: str, limit: int = 180, *, ignore_primary_err: bool = False) -> str:
    """Extract a sanitized 1-line AssertionError cause from pytest output, or ''."""
    if not out:
        return ""
    clean = _HOST_PATH_RE.sub("<path>", _ANSI_RE.sub("", out))
    exc = ""
    loc = ""
    node = ""
    for raw in clean.splitlines():
        line = " ".join(raw.split())
        if not line:
            continue
        if not ignore_primary_err and _PRIMARY_ERR_RE.search(line):
            return ""
        if not exc:
            m = _PYTEST_ASSERT_EXC_RE.match(line)
            if m:
                exc = m.group(1)
        if not loc:
            m = _PYTEST_ASSERT_LOC_RE.match(line)
            if m:
                loc = f"{m.group(1)}:{m.group(2)}"
        if not node:
            m = _PYTEST_FAILED_RE.match(line)
            if m:
                node = m.group(1)
                detail = (m.group(2) or "").strip()
                if not exc and detail.startswith("AssertionError"):
                    exc = detail
    if not exc and not loc:
        return ""
    cause = exc or "AssertionError"
    if loc and node:
        cause = f"{cause} (at {loc} in {node})"
    elif loc:
        cause = f"{cause} (at {loc})"
    elif node:
        cause = f"{cause} (at {node})"
    if len(cause) > limit:
        return cause[: limit - 3] + "..."
    return cause


def _checked_git(work: Path, command: str, *args: str) -> None:
    if not git(work, command, *args).ok:
        raise RuntimeError(f"scratch git {command} failed")


def revert_fix(work: Path, base: str, changed, *, multilang: bool = False,
               test_globs: tuple[str, ...] = ()) -> tuple[str, ...]:
    """Put every non-test changed file back to its base state; return those files."""
    fix = tuple(p for p in changed if not is_test_file(p, multilang=multilang, test_globs=test_globs))
    if fix:
        # Git restores deletions and removes additions in one operation. A lookup
        # failure must never be interpreted as evidence that a path was added.
        _checked_git(work, "restore", f"--source={base}", "--staged", "--worktree", "--",
                     *(f":(literal){path}" for path in fix))
    return fix


def restore(work: Path) -> None:
    _checked_git(work, "reset", "--hard", "--quiet", "HEAD")
    _checked_git(work, "clean", "-fdxq", *clean_excludes(work))


def run_tests(work: Path, test_cmd: str, env=None, *, changed=(), timeout: float = TEST_TIMEOUT,
              runner: str = "pytest", build_cmd: str | None = None,
              build_timeout: float | None = None, junit_dir: str | None = None,
              nunit_xml: str | None = None, engine_dir: str | None = None):
    env = with_node_bin_path(work, env)
    if runner == "generic":
        from mark_skeptic import generic_observer
        return generic_observer.observe(work, test_cmd, timeout, env, changed=changed,
                                        build_cmd=build_cmd, build_timeout=build_timeout)
    if runner == "ctest":
        from mark_skeptic import ctest_observer
        return ctest_observer.observe(work, test_cmd, timeout, env, changed=changed,
                                      build_cmd=build_cmd, build_timeout=build_timeout)
    if runner == "junit":
        from mark_skeptic import junit_observer
        return junit_observer.observe(work, test_cmd, timeout, env, changed=changed,
                                      junit_dir=junit_dir, build_cmd=build_cmd, build_timeout=build_timeout)
    if runner == "tap":
        from mark_skeptic import tap_observer
        return tap_observer.observe(work, test_cmd, timeout, env, changed=changed,
                                    build_cmd=build_cmd, build_timeout=build_timeout)
    if runner == "java":
        from mark_skeptic import java_observer
        report_dirs = (junit_dir,) if junit_dir else ()
        return java_observer.observe(work, test_cmd, timeout, env, changed=changed,
                                     report_dirs=report_dirs, build_cmd=build_cmd, build_timeout=build_timeout)
    if runner == "godot":
        from mark_skeptic import godot_observer
        return godot_observer.observe(work, test_cmd, timeout, env, changed=changed,
                                      build_cmd=build_cmd, build_timeout=build_timeout, junit_dir=junit_dir)
    if runner == "unity":
        from mark_skeptic import unity_observer
        return unity_observer.observe(work, test_cmd, timeout, env, changed=changed,
                                      build_cmd=build_cmd, build_timeout=build_timeout,
                                      nunit_xml=nunit_xml, junit_dir=junit_dir)
    if runner == "unreal":
        from mark_skeptic import unreal_observer
        return unreal_observer.observe(work, test_cmd, timeout, env, changed=changed,
                                       build_cmd=build_cmd, build_timeout=build_timeout,
                                       engine_dir=engine_dir)
    if build_cmd and build_cmd.strip():
        from mark_skeptic.generic_observer import run_build
        failed = run_build(work, build_cmd, timeout if build_timeout is None else build_timeout, env)
        if failed is not None:
            return failed
    if runner == "node":
        from mark_skeptic import node_observer
        return node_observer.observe(work, test_cmd, timeout, env, changed=changed)
    return observe(work, test_cmd, timeout, env, changed=changed)


def check(work: Path, base: str, changed, test_cmd: str, timeout: float = TEST_TIMEOUT, *,
          runner: str = "pytest", test_globs: tuple[str, ...] = (),
          build_cmd: str | None = None, build_timeout: float | None = None,
          junit_dir: str | None = None, nunit_xml: str | None = None,
          engine_dir: str | None = None) -> RedFirstResult:
    """Both runs must finish the same cases. A setup, import or collection failure cannot establish red."""
    try:
        fix = revert_fix(work, base, changed, multilang=runner != "pytest", test_globs=test_globs)
        reverted = (run_tests(work, test_cmd, changed=fix, timeout=timeout, runner=runner,
                              build_cmd=build_cmd, build_timeout=build_timeout, junit_dir=junit_dir,
                              nunit_xml=nunit_xml, engine_dir=engine_dir)
                    if fix else None)
    finally:
        restore(work)
    try:
        restored = run_tests(work, test_cmd, timeout=timeout, runner=runner,
                             build_cmd=build_cmd, build_timeout=build_timeout, junit_dir=junit_dir,
                             nunit_xml=nunit_xml, engine_dir=engine_dir)
    finally:
        restore(work)
    n = len(restored.cases)
    detail = _restored_failure_detail(restored, runner)
    if reverted is None:
        return RedFirstResult(False, False, restored.ok, detail or "no production file in the patch", "", n)
    got = reverted.outcome
    if reverted.ok:
        return RedFirstResult(True, False, restored.ok,
                              "targeted tests still pass with the fix reverted (tautological)", got, n)
    if got not in ("assertion", "production"):
        msg = _unverified_failure_detail(reverted, runner)
        return RedFirstResult(True, False, restored.ok, msg, got, n)
    if restored.ok and reverted.cases != restored.cases:
        return RedFirstResult(True, False, False, "test collection changed between revisions", got, n)
    return RedFirstResult(True, True, restored.ok, detail, got, n)


def _restored_failure_detail(restored, runner: str) -> str:
    """Actionable, sanitized 1-line explanation when targeted tests fail on the patched tree."""
    if restored.ok:
        return ""
    base_msg = "targeted tests did not complete cleanly on the patched tree"
    hint = restored.detail
    if not hint:
        if restored.outcome == "assertion":
            hint = (
                _assertion_callfail_hint(restored.out, ignore_primary_err=True)
                or _reverted_error_hint(restored.out)
            )
        else:
            hint = _reverted_error_hint(restored.out)
    return f"{base_msg}; cause: {hint}" if hint else base_msg


def _unverified_failure_detail(reverted, runner: str) -> str:
    got = reverted.outcome
    if got == "callfail":
        if runner == "generic":
            base_msg = (
                "reverted run lacks a verified behavioral failure "
                "(test binary crashed with a fatal signal such as SIGSEGV/SIGILL/SIGBUS/SIGFPE "
                "instead of failing an assertion)"
            )
        else:
            assertion_hint = _assertion_callfail_hint(reverted.out)
            if assertion_hint:
                base_msg = (
                    "reverted run lacks a verified behavioral failure "
                    "(AssertionError was raised outside the accepted test/helper assertion path; "
                    "use an assert statement or unittest self.assert* in the test file instead of "
                    "raise AssertionError or an external helper module)"
                )
                return f"{base_msg}; cause: {assertion_hint}"
            base_msg = (
                "reverted run lacks a verified behavioral failure "
                "(test raised a non-assertion exception; use assert with .get() or None checks "
                "instead of uncaught KeyError/AttributeError/IndexError)"
            )
    else:
        base_msg = (
            "reverted run lacks a verified behavioral failure (setup, import, "
            "collection, deselection or unsupported runner)"
        )
    hint = reverted.detail or _reverted_error_hint(reverted.out)
    return f"{base_msg}; cause: {hint}" if hint else base_msg


def _partition_changed(work: Path, base: str, changed) -> tuple[tuple[str, ...], tuple[str, ...]]:
    '''Split changed paths into (existed_in_base, added_in_head) via git diff --name-status.'''
    res = git(work, "diff", "--name-status", "--no-renames", "-z", base, "HEAD")
    if not res.ok:
        raise RuntimeError("scratch git diff --name-status failed")
    tokens = res.out.split("\0")
    added: set[str] = set()
    i = 0
    while i + 1 < len(tokens):
        status = tokens[i]
        path = tokens[i + 1]
        i += 2
        if not status:
            break
        if status == "A":
            added.add(path)
    base_paths = tuple(p for p in changed if p not in added)
    added_paths = tuple(p for p in changed if p in added)
    return base_paths, added_paths


def check_test_only(work: Path, base: str, changed, test_cmd: str, timeout: float = TEST_TIMEOUT, *,
                    runner: str = "pytest", test_globs: tuple[str, ...] = (),
                    build_cmd: str | None = None,
                    build_timeout: float | None = None, junit_dir: str | None = None,
                    nunit_xml: str | None = None, engine_dir: str | None = None) -> RedFirstResult:
    '''Test-only base-vs-head check: verify broken-test repairs against base, or falsify added assertions on a green base.'''
    base_paths, added_paths = _partition_changed(work, base, changed)
    try:
        if base_paths:
            _checked_git(work, "restore", f"--source={base}", "--staged", "--worktree", "--",
                         *(f":(literal){path}" for path in base_paths))
            reverted = run_tests(work, test_cmd, timeout=timeout, runner=runner,
                                 build_cmd=build_cmd, build_timeout=build_timeout, junit_dir=junit_dir,
                                 nunit_xml=nunit_xml, engine_dir=engine_dir)
        else:
            reverted = None
    finally:
        restore(work)
    try:
        restored = run_tests(work, test_cmd, timeout=timeout, runner=runner,
                             build_cmd=build_cmd, build_timeout=build_timeout, junit_dir=junit_dir,
                             nunit_xml=nunit_xml, engine_dir=engine_dir)
    finally:
        restore(work)
    n = len(restored.cases)
    detail = _restored_failure_detail(restored, runner)
    # Path 1: broken-test repair (base failed, head fixes it).
    if reverted is not None and not reverted.ok:
        got = reverted.outcome
        accepted = ("assertion", "production", "callfail") if (not added_paths and runner != "generic") else (
            "assertion", "production"
        )
        if got not in accepted:
            msg = _unverified_failure_detail(reverted, runner)
            return RedFirstResult(True, False, restored.ok, msg, got, n)
        if restored.ok and not reverted.cases.issubset(restored.cases):
            return RedFirstResult(True, False, False,
                                  "test cases present on base were dropped or renamed in the patch", got, n)
        return RedFirstResult(True, True, restored.ok, detail, got, n)

    # Path 2: additive test-only patch on a green base (or brand-new test file).
    base_outcome = reverted.outcome if reverted is not None else "none"
    if not restored.ok:
        return RedFirstResult(True, False, False, detail, base_outcome, n)
    if reverted is not None and not reverted.cases.issubset(restored.cases):
        return RedFirstResult(True, False, False,
                              "test cases present on base were dropped or renamed in the patch", base_outcome, n)

    from mark_skeptic import test_only_mutants
    candidates = test_only_mutants.extract_additive_mutants(
        work, base, changed, test_globs=test_globs,
    )
    if not candidates:
        return RedFirstResult(
            True, False, restored.ok,
            "targeted tests still pass on base and patch adds no falsifiable assertion (tautological)",
            base_outcome, n,
        )
    for cand in candidates:
        try:
            if not test_only_mutants.apply_mutant(work, cand):
                continue
            mutated = run_tests(work, test_cmd, timeout=timeout, runner=runner,
                                build_cmd=build_cmd, build_timeout=build_timeout, junit_dir=junit_dir,
                                nunit_xml=nunit_xml, engine_dir=engine_dir)
        finally:
            restore(work)
        if not mutated.ok and mutated.outcome in ("assertion", "production"):
            return RedFirstResult(True, True, restored.ok, "", f"additive-{mutated.outcome}", n)
    return RedFirstResult(
        True, False, restored.ok,
        "added assertion(s) did not fail when falsified (tautological or unexecuted)",
        base_outcome, n,
    )
