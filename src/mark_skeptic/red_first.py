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
    r"|SyntaxError:|TypeError:|ReferenceError:|error CS\d+:|error\[E\d+\]:"
)
_FALLBACK_ERR_RE = re.compile(r"\b(?:ERROR:|Error:|FAILED:|cannot find\b|undefined:)")


def _reverted_error_hint(out: str, limit: int = 180) -> str:
    """Extract a sanitized 1-line error cause from reverted test output, or '' if none."""
    if not out:
        return ""
    clean = _ANSI_RE.sub("", out)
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
        return ""
    chosen = _HOST_PATH_RE.sub("<path>", chosen)
    if len(chosen) > limit:
        return chosen[: limit - 3] + "..."
    return chosen


def revert_fix(work: Path, base: str, changed, *, multilang: bool = False,
               test_globs: tuple[str, ...] = ()) -> tuple[str, ...]:
    """Put every non-test changed file back to its base state; return those files."""
    fix = tuple(p for p in changed if not is_test_file(p, multilang=multilang, test_globs=test_globs))
    for path in fix:
        if git(work, "cat-file", "-e", f"{base}:{path}").ok:
            git(work, "checkout", base, "--", path)
        else:
            (work / path).unlink(missing_ok=True)
    return fix


def restore(work: Path) -> None:
    git(work, "reset", "--hard", "--quiet", "HEAD")
    git(work, "clean", "-fdxq", *clean_excludes(work))


def run_tests(work: Path, test_cmd: str, env=None, *, changed=(), timeout: float = TEST_TIMEOUT,
              runner: str = "pytest", build_cmd: str | None = None,
              build_timeout: float | None = None, junit_dir: str | None = None,
              nunit_xml: str | None = None):
    env = with_node_bin_path(work, env)
    if runner == "generic":
        from mark_skeptic import generic_observer
        return generic_observer.observe(work, test_cmd, timeout, env, changed=changed,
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
          junit_dir: str | None = None, nunit_xml: str | None = None) -> RedFirstResult:
    """Both runs must finish the same cases. A setup, import or collection failure cannot establish red."""
    try:
        fix = revert_fix(work, base, changed, multilang=runner != "pytest", test_globs=test_globs)
        reverted = (run_tests(work, test_cmd, changed=fix, timeout=timeout, runner=runner,
                              build_cmd=build_cmd, build_timeout=build_timeout, junit_dir=junit_dir,
                              nunit_xml=nunit_xml)
                    if fix else None)
    finally:
        restore(work)
    try:
        restored = run_tests(work, test_cmd, timeout=timeout, runner=runner,
                             build_cmd=build_cmd, build_timeout=build_timeout, junit_dir=junit_dir,
                             nunit_xml=nunit_xml)
    finally:
        restore(work)
    n = len(restored.cases)
    detail = "" if restored.ok else "targeted tests did not complete cleanly on the patched tree"
    if reverted is None:
        return RedFirstResult(False, False, restored.ok, detail or "no production file in the patch", "", n)
    got = reverted.outcome
    if reverted.ok:
        return RedFirstResult(True, False, restored.ok,
                              "targeted tests still pass with the fix reverted (tautological)", got, n)
    if got not in ("assertion", "production"):
        base_msg = (
            "reverted run lacks a verified behavioral failure (setup, import, "
            "collection, deselection or unsupported runner)"
        )
        hint = _reverted_error_hint(reverted.out)
        msg = f"{base_msg}; cause: {hint}" if hint else base_msg
        return RedFirstResult(True, False, restored.ok, msg, got, n)
    if restored.ok and reverted.cases != restored.cases:
        return RedFirstResult(True, False, False, "test collection changed between revisions", got, n)
    return RedFirstResult(True, True, restored.ok, detail, got, n)
