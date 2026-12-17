"""Bounded single-edit mutants: validated, applied to changed production files only, run in copies.

A candidate is run only if it edits a production file the patch changed, its 'old' text occurs
exactly once, it overlaps a line the patch added or changed, it is not whitespace-only, and (for
Python files) the mutated file still parses. Survivors and errors are rerun serially before they count.
"""
from __future__ import annotations

import ast
import os
import re
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from threading import Lock

from mark_skeptic.models import MutantResult, MutantSpec
from mark_skeptic.proc import git
from mark_skeptic.red_first import TEST_TIMEOUT, run_tests
from mark_skeptic.scope import is_test_path

MAX_MUTANTS = 12
MAX_WORKERS = 4
MAX_SNIPPET = 4000
_COPY_IGNORE = shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache")
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)


def is_trivial(spec: MutantSpec) -> bool:
    """Whitespace-only edits cannot change behaviour."""
    return re.sub(r"\s+", "", spec.old) == re.sub(r"\s+", "", spec.new)


def touched_lines(work: Path, base: str, path: str) -> frozenset[int]:
    """Post-patch line numbers the patch added or changed in path (a deletion marks its neighbours)."""
    d = git(work, "diff", "-U0", "--no-renames", "--no-ext-diff", base, "HEAD", "--", path)
    lines: set[int] = set()
    for start, count in _HUNK.findall(d.out if d.ok else ""):
        s, n = int(start), 1 if count == "" else int(count)
        lines.update(range(s, s + n) if n else (s, s + 1))
    return frozenset(lines)


def validate(spec: MutantSpec, production: frozenset[str], work: Path, touched) -> str:
    """'' when the candidate may run, else why it is inadmissible."""
    p = PurePosixPath(spec.path)
    if p.is_absolute() or ".." in p.parts or spec.path not in production or is_test_path(spec.path):
        return "not a production file changed by the patch"
    if not spec.old or len(spec.old) > MAX_SNIPPET or len(spec.new) > MAX_SNIPPET:
        return "empty or oversized snippet"
    target = work / spec.path
    try:
        text = target.read_text()
    except (OSError, UnicodeDecodeError):
        return "file unreadable"
    n = text.count(spec.old)
    if n != 1:
        return f"'old' text occurs {n} times in {spec.path}, need exactly 1"
    start = text[: text.index(spec.old)].count("\n") + 1
    span = set(range(start, start + spec.old.count("\n") + 1))
    if not span & set(touched(spec.path)):
        return "mutant does not touch lines the patch changed"
    if spec.path.endswith(".py"):
        try:
            ast.parse(text.replace(spec.old, spec.new))
        except (SyntaxError, ValueError):
            return "mutant is not valid Python"
    return ""


def _attempt(slot: int, spec: MutantSpec, work: Path, scratch: Path, test_cmd: str, original,
             timeout: float) -> MutantResult:
    copy = scratch / f"slot-{slot}"
    try:
        shutil.rmtree(copy, ignore_errors=True)
        shutil.copytree(work, copy, ignore=_COPY_IGNORE)
        (copy / ".tmp").mkdir()
        target = copy / spec.path
        target.write_text(target.read_text().replace(spec.old, spec.new))
        proc = run_tests(copy, test_cmd, {**os.environ, "TMPDIR": str(copy / ".tmp")},
                         changed=(spec.path,), timeout=timeout)
        if proc.ok:
            return MutantResult(spec, "survived")
        if proc.outcome not in ("assertion", "production"):
            return MutantResult(spec, "error", f"no completed behavioral failure (rc={proc.rc})")
        baseline = original()
        if not baseline:
            return MutantResult(spec, "error", "unmodified control run did not pass")
        if proc.cases != baseline:
            return MutantResult(spec, "error", "mutant lacks a matching clean test collection")
        return MutantResult(spec, "killed")
    except OSError as exc:
        return MutantResult(spec, "error", f"{type(exc).__name__}")
    finally:
        shutil.rmtree(copy, ignore_errors=True)


def run_mutants(specs, changed, work: Path, scratch: Path, test_cmd: str, base: str, *,
                max_mutants: int = MAX_MUTANTS, timeout: float = TEST_TIMEOUT) -> tuple[MutantResult, ...]:
    """Inadmissible and trivial specs are reported, not run; survivors/errors are rerun serially."""
    specs = list(specs)[: max(0, max_mutants)]
    production = frozenset(p for p in changed if not is_test_path(p))
    cache: dict[str, frozenset[int]] = {}

    def touched(path: str) -> frozenset[int]:
        if path not in cache:
            cache[path] = touched_lines(work, base, path)
        return cache[path]

    results: list[MutantResult | None] = [None] * len(specs)
    seen: set[tuple[str, str, str]] = set()
    runnable = []
    for i, spec in enumerate(specs):
        key = (spec.path, spec.old, spec.new)
        why = "duplicate of an earlier mutant" if key in seen else validate(spec, production, work, touched)
        seen.add(key)
        if why:
            results[i] = MutantResult(spec, "invalid", why)
        elif is_trivial(spec):
            results[i] = MutantResult(spec, "trivial")
        else:
            runnable.append(i)
    if not runnable:
        return tuple(r for r in results if r is not None)
    scratch.mkdir(parents=True, exist_ok=True)
    control = scratch / "unmodified"
    lock = Lock()
    cases = None

    def original():
        # Pay for one pristine control only when a kill would be credited.
        nonlocal cases
        with lock:
            if cases is None:
                try:
                    shutil.copytree(work, control, ignore=_COPY_IGNORE)
                    (control / ".tmp").mkdir()
                    run = run_tests(control, test_cmd, {**os.environ, "TMPDIR": str(control / ".tmp")},
                                    timeout=timeout)
                    cases = run.cases if run.ok else frozenset()
                finally:
                    shutil.rmtree(control, ignore_errors=True)
            return cases

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        first = list(pool.map(lambda i: _attempt(i, specs[i], work, scratch, test_cmd, original, timeout),
                              runnable))
    for i, r in zip(runnable, first):
        results[i] = (_attempt(i, specs[i], work, scratch, test_cmd, original, timeout)
                      if r.status in ("survived", "error") else r)
    return tuple(r for r in results if r is not None)
