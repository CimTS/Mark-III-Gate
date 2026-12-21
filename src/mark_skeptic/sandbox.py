"""Scratch clone at the base commit, candidate application, and identity binding.

The source repository is only read. All edits happen in a --no-hardlinks clone with
its origin removed, inside a private scratch root.
"""
from __future__ import annotations

import os
import re
import shutil
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path

from mark_skeptic.models import IdentityResult
from mark_skeptic.proc import git, git_bytes, run

HEX40 = re.compile(r"[0-9a-f]{40}")
CLONE_TIMEOUT = 600
MAX_DETAIL = 300
# A fixed date keeps scratch commit ids reproducible for the same candidate.
FIXED_DATE = "2000-01-01T00:00:00+00:00"
_NODE_MODULES = "node_modules"
_LINKED_MANIFEST = "mark-skeptic-node-modules"
_GIT_PATTERN_SPECIAL = re.compile(r"([\\*?\[\]])")


def make_root(tmp_root: str | Path | None = None) -> Path:
    if tmp_root is not None:
        Path(tmp_root).mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix="mark-skeptic-", dir=tmp_root))


def remove_root(root: Path) -> None:
    unlink_node_modules(root / "repo")
    shutil.rmtree(root, ignore_errors=True)


def _escape_git_pattern(rel_posix: str) -> str:
    return "/" + _GIT_PATTERN_SPECIAL.sub(r"\\\1", rel_posix)


def _safe_node_modules_target(src_real: Path, rel: Path) -> Path | None:
    src_dir = src_real / rel
    src_nm = src_dir / _NODE_MODULES
    if not os.path.lexists(src_nm):
        return None
    try:
        parent_real = src_dir.resolve(strict=True)
        target_real = src_nm.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if not target_real.is_dir():
        return None
    if not parent_real.is_relative_to(src_real) or not target_real.is_relative_to(src_real):
        return None
    if parent_real.is_relative_to(target_real):
        return None
    return target_real


def _record_linked_node_modules(work: Path, linked: Sequence[str]) -> None:
    git_dir = work / ".git"
    if not git_dir.is_dir():
        return
    (git_dir / _LINKED_MANIFEST).write_text("\n".join(linked) + "\n", encoding="utf-8")
    exclude = git_dir / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    existing_lines = set(existing.splitlines())
    additions = [p for p in (_escape_git_pattern(rel) for rel in linked) if p not in existing_lines]
    if additions:
        sep = "" if not existing or existing.endswith("\n") else "\n"
        exclude.write_text(existing + sep + "\n".join(additions) + "\n", encoding="utf-8")


def expose_node_modules(src: Path, work: Path) -> tuple[str, ...]:
    """Symlink untracked/gitignored node_modules from src into matching dirs of work and hide from git."""
    src_real = src.resolve()
    linked: list[str] = []
    for dirpath, dirnames, _ in os.walk(work, followlinks=False):
        cur = Path(dirpath)
        rel = cur.relative_to(work)
        dst = cur / _NODE_MODULES
        if not os.path.lexists(dst):
            target = _safe_node_modules_target(src_real, rel)
            if target is not None:
                dst.symlink_to(target, target_is_directory=True)
                linked.append((rel / _NODE_MODULES).as_posix())
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in (".git", _NODE_MODULES) and not (cur / d).is_symlink()
        )
    if linked:
        _record_linked_node_modules(work, linked)
    return tuple(linked)


def _slot_manifest(work: Path) -> Path:
    return work.parent / f".{work.name}.{_LINKED_MANIFEST}"


def has_linked_node_modules_manifest(work: Path) -> bool:
    """True when work has a linked node_modules manifest (git scratch clone or mutant/control slot)."""
    return (work / ".git" / _LINKED_MANIFEST).is_file() or _slot_manifest(work).is_file()


def record_slot_node_modules(slot: Path, linked: Sequence[str]) -> None:
    """Record linked node_modules paths for a .git-less mutant or control copy."""
    if not linked:
        return
    _slot_manifest(slot).write_text("\n".join(linked) + "\n", encoding="utf-8")


def clear_slot_node_modules(slot: Path) -> None:
    """Remove any sidecar linked node_modules manifest for a mutant or control copy."""
    _slot_manifest(slot).unlink(missing_ok=True)


def linked_node_modules(work: Path) -> tuple[str, ...]:
    """Return repo-relative POSIX paths of node_modules symlinks created in work."""
    manifest = work / ".git" / _LINKED_MANIFEST
    if not manifest.is_file():
        manifest = _slot_manifest(work)
        if not manifest.is_file():
            return ()
    return tuple(line for line in manifest.read_text(encoding="utf-8").splitlines() if line)


def linked_node_modules_targets(work: Path) -> tuple[Path, ...]:
    """Return unique resolved target directories for linked node_modules symlinks in work."""
    targets: set[Path] = set()
    for rel in linked_node_modules(work):
        link = work / rel
        if not link.is_symlink():
            continue
        try:
            resolved = link.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if resolved.is_dir():
            targets.add(resolved)
    return tuple(sorted(targets))


def readonly_node_modules_argv(
    work: Path,
    cmd: Sequence[str],
    *,
    bwrap_bin: str | None = None,
) -> list[str] | None:
    """Wrap cmd in a bubblewrap mount namespace with linked node_modules read-only.

    Returns list(cmd) unchanged when work has no linked node_modules.
    Returns None (fail closed) if linked node_modules exist but read-only isolation
    cannot be established (missing bwrap or broken symlink target).
    """
    if not linked_node_modules(work):
        return list(cmd)
    targets = linked_node_modules_targets(work)
    if not targets:
        return None
    bwrap = bwrap_bin if bwrap_bin is not None else (shutil.which("bwrap") or "")
    if not bwrap:
        return None
    argv: list[str] = [bwrap, "--die-with-parent", "--dev-bind", "/", "/"]
    for target in targets:
        t = str(target)
        argv.extend(("--ro-bind", t, t))
    argv.append("--")
    argv.extend(cmd)
    return argv


def clean_excludes(work: Path) -> tuple[str, ...]:
    """Return git clean '-e <pattern>' args preserving linked node_modules symlinks."""
    args: list[str] = []
    for rel in linked_node_modules(work):
        args.extend(("-e", _escape_git_pattern(rel)))
    return tuple(args)


def unlink_node_modules(tree: Path, linked: Iterable[str] | None = None) -> None:
    """Unlink only linked node_modules symlinks inside tree; never remove real dirs."""
    rels = linked_node_modules(tree) if linked is None else linked
    for rel in rels:
        link = tree / rel
        if link.is_symlink():
            link.unlink(missing_ok=True)


def node_bin_dirs(work: Path) -> tuple[Path, ...]:
    """Return existing node_modules/.bin dirs in work (shallowest first, then POSIX path)."""
    work_path = Path(work)
    if not work_path.is_dir():
        return ()
    found: list[tuple[int, str, Path]] = []
    for dirpath, dirnames, _ in os.walk(work_path, followlinks=False):
        cur = Path(dirpath)
        nm_bin = cur / _NODE_MODULES / ".bin"
        if nm_bin.is_dir():
            rel = cur.relative_to(work_path)
            found.append((len(rel.parts), rel.as_posix(), nm_bin))
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in (".git", _NODE_MODULES) and not (cur / d).is_symlink()
        )
    found.sort(key=lambda item: (item[0], item[1]))
    return tuple(item[2] for item in found)


def with_node_bin_path(work: Path, env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Prepend existing work node_modules/.bin dirs to PATH without duplicating entries."""
    merged = dict(os.environ if env is None else env)
    bins = node_bin_dirs(work)
    if not bins:
        return merged
    existing = [p for p in merged.get("PATH", "").split(os.pathsep) if p]
    seen = set(existing)
    additions = [str(b) for b in bins if str(b) not in seen]
    if not additions:
        return merged
    merged["PATH"] = os.pathsep.join([*additions, *existing])
    return merged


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
            patch: str | Path | None = None, deps_repo: str | Path | None = None) -> tuple[Path, IdentityResult]:
    """Clone repo into root/repo at base and apply the candidate (head range or patch file)."""
    work = root / "repo"

    def fail(why: str, infra: bool = True):
        return work, IdentityResult(False, detail=why, infra=infra)

    if (head is None) == (patch is None):
        return fail("exactly one of head or patch is required")
    src = Path(repo).expanduser()
    if not src.is_dir() or not git(src, "rev-parse", "--git-dir").ok:
        return fail("repository is not a readable git work tree")
    deps_src = src
    if deps_repo is not None:
        deps_src = Path(deps_repo).expanduser()
        if not deps_src.is_dir():
            return fail("deps-repo is not a readable directory")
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
    c = run(["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
             "clone", "--no-hardlinks", "--quiet", "--no-checkout", str(src.resolve()), str(work)],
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
    expose_node_modules(deps_src, work)
    return work, IdentityResult(True, base_sha, head_sha or applied, tree, changed)
