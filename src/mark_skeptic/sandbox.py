"""Scratch clone at the base commit, candidate application, and identity binding.

The source repository is only read. All edits happen in a --no-hardlinks clone with
its origin removed, inside a private scratch root.
"""
from __future__ import annotations

import os
import re
import shutil
import tempfile
from pathlib import Path

from mark_skeptic.models import IdentityResult
from mark_skeptic.proc import git, git_bytes, run

HEX40 = re.compile(r"[0-9a-f]{40}")
CLONE_TIMEOUT = 600
MAX_DETAIL = 300
# A fixed date keeps scratch commit ids reproducible for the same candidate.
FIXED_DATE = "2000-01-01T00:00:00+00:00"


def make_root(tmp_root: str | Path | None = None) -> Path:
    if tmp_root is not None:
        Path(tmp_root).mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix="mark-skeptic-", dir=tmp_root))


def remove_root(root: Path) -> None:
    shutil.rmtree(root, ignore_errors=True)


def resolve(repo: str | Path, rev: str) -> str | None:
    """Full commit SHA for rev in repo, or None."""
    if not rev or rev.startswith("-"):
        return None
    p = git(repo, "rev-parse", "--verify", "--quiet", "--end-of-options", rev + "^{commit}")
    sha = p.out.strip()
    return sha if p.ok and HEX40.fullmatch(sha) else None


def _short(text: str) -> str:
    return " ".join(text.split())[:MAX_DETAIL]


def _commit(work: Path) -> str:
    c = git(work, "commit", "--quiet", "--no-verify", "-m", "mark-skeptic candidate",
            env={**os.environ, "GIT_AUTHOR_DATE": FIXED_DATE, "GIT_COMMITTER_DATE": FIXED_DATE})
    return "" if c.ok else f"cannot commit the candidate: {_short(c.out)}"


def _apply_file(work: Path, patch: Path) -> str:
    data = patch.read_bytes()
    if not data.strip():
        return "patch is empty"
    if data.startswith(b"From "):
        am = git(work, "am", "--quiet", "--committer-date-is-author-date", str(patch))
        if not am.ok:
            git(work, "am", "--abort")
            return f"git am failed: {_short(am.out)}"
        return ""
    ap = git(work, "apply", "--index", "--whitespace=nowarn", str(patch))
    if not ap.ok:
        return f"git apply failed: {_short(ap.out)}"
    return _commit(work)


def prepare(repo: str | Path, base: str, root: Path, *, head: str | None = None,
            patch: str | Path | None = None) -> tuple[Path, IdentityResult]:
    """Clone repo into root/repo at base and apply the candidate (head range or patch file)."""
    work = root / "repo"

    def fail(why: str, infra: bool = True):
        return work, IdentityResult(False, detail=why, infra=infra)

    if (head is None) == (patch is None):
        return fail("exactly one of head or patch is required")
    src = Path(repo).expanduser()
    if not src.is_dir() or not git(src, "rev-parse", "--git-dir").ok:
        return fail("repository is not a readable git work tree")
    base_sha = resolve(src, base)
    if base_sha is None:
        return fail(f"base {base!r} is not a commit in the repository")
    head_sha = ""
    if head is not None:
        head_sha = resolve(src, head) or ""
        if not head_sha:
            return fail(f"head {head!r} is not a commit in the repository")
        if head_sha == base_sha:
            return fail("head equals base: nothing to verify")
    c = run(["git", "clone", "--no-hardlinks", "--quiet", "--no-checkout", str(src.resolve()), str(work)],
            cwd=root, timeout=CLONE_TIMEOUT)
    if not c.ok:
        return fail(f"clone failed: {_short(c.out)}")
    if not git(work, "remote", "remove", "origin").ok:
        return fail("cannot drop origin from the scratch clone")
    if not git(work, "checkout", "--quiet", "--detach", base_sha).ok:
        return fail(f"base {base_sha} is not checkable in the scratch clone")
    expected_tree = ""
    if head is not None:
        diff = git_bytes(src, "diff", "--binary", "--full-index", "--no-renames", "--no-ext-diff",
                         "--no-textconv", base_sha, head_sha)
        if diff is None:
            return fail("cannot diff base..head in the repository")
        if not diff.strip():
            return fail("base..head changes no files")
        candidate = root / "candidate.patch"
        candidate.write_bytes(diff)
        ap = git(work, "apply", "--index", "--whitespace=nowarn", str(candidate))
        if not ap.ok:
            return fail(f"base..head diff does not apply in the scratch clone: {_short(ap.out)}")
        why = _commit(work)
        if why:
            return fail(why)
        tree_p = git(src, "rev-parse", head_sha + "^{tree}")
        expected_tree = tree_p.out.strip() if tree_p.ok else ""
    else:
        path = Path(patch).expanduser()
        if not path.is_file():
            return fail("patch file not found")
        why = _apply_file(work, path.resolve())
        if why:
            return fail(why)
    applied = git(work, "rev-parse", "HEAD").out.strip()
    tree = git(work, "rev-parse", "HEAD^{tree}").out.strip()
    names = git(work, "diff", "--no-renames", "--name-only", "-z", base_sha, "HEAD")
    if not names.ok:
        return fail("git diff failed in the scratch clone")
    changed = tuple(sorted(n for n in names.out.split("\0") if n))
    if not changed:
        return fail("candidate changes no files")
    if head is not None and tree != expected_tree:
        # The reviewed tree must be byte-identical to the claimed head.
        return work, IdentityResult(False, base_sha, head_sha, tree, changed,
                                    f"applied tree {tree} != head tree {expected_tree or 'unknown'}")
    return work, IdentityResult(True, base_sha, head_sha or applied, tree, changed)
