"""Red-first: with the production fix reverted the tests must fail; restored, they must pass."""
from __future__ import annotations

from pathlib import Path

from mark_skeptic.evidence import observe
from mark_skeptic.models import RedFirstResult
from mark_skeptic.proc import git
from mark_skeptic.scope import is_test_path

TEST_TIMEOUT = 600


def revert_fix(work: Path, base: str, changed) -> tuple[str, ...]:
    """Put every non-test changed file back to its base state; return those files."""
    fix = tuple(p for p in changed if not is_test_path(p))
    for path in fix:
        if git(work, "cat-file", "-e", f"{base}:{path}").ok:
            git(work, "checkout", base, "--", path)
        else:
            (work / path).unlink(missing_ok=True)
    return fix


def restore(work: Path) -> None:
    git(work, "reset", "--hard", "--quiet", "HEAD")
    git(work, "clean", "-fdq")


def run_tests(work: Path, test_cmd: str, env=None, *, changed=(), timeout: float = TEST_TIMEOUT):
    return observe(work, test_cmd, timeout, env, changed=changed)


def check(work: Path, base: str, changed, test_cmd: str, timeout: float = TEST_TIMEOUT) -> RedFirstResult:
    """Both runs must finish the same cases. A setup, import or collection failure cannot establish red."""
    try:
        fix = revert_fix(work, base, changed)
        reverted = run_tests(work, test_cmd, changed=fix, timeout=timeout) if fix else None
    finally:
        restore(work)
    try:
        restored = run_tests(work, test_cmd, timeout=timeout)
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
        return RedFirstResult(True, False, restored.ok,
                              "reverted run lacks a verified behavioral failure (setup, import, "
                              "collection, deselection or unsupported runner)", got, n)
    if restored.ok and reverted.cases != restored.cases:
        return RedFirstResult(True, False, False, "test collection changed between revisions", got, n)
    return RedFirstResult(True, True, restored.ok, detail, got, n)
