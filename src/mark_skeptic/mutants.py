"""Bounded single-edit mutants: validated, applied to changed production files only, run in copies.

A candidate is run only if it edits a production file the patch changed, its 'old' text occurs
exactly once, its actual edits stay on patch-touched lines (insertions may border them), it is
not whitespace-only, and (for Python files) the mutated file still parses. Survivors and errors
are rerun serially before they count.
"""
from __future__ import annotations

import ast
import os
import re
import shutil
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher
from pathlib import Path, PurePosixPath
from threading import Lock

from mark_skeptic.models import MutantResult, MutantSpec
from mark_skeptic.proc import git
from mark_skeptic.red_first import TEST_TIMEOUT, run_tests
from mark_skeptic.scope import is_language_test_path, is_lockfile, is_test_path

MAX_MUTANTS = 12
MAX_WORKERS = 4
MAX_SNIPPET = 4000
_COPY_IGNORE = shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache")
NODE_CHECKED = (".js", ".mjs", ".cjs")
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)


def production_files(changed, runner: str = "pytest") -> tuple[str, ...]:
    """Changed non-test files, sorted: the same classification run_mutants validates mutants against."""
    test = is_language_test_path if runner != "pytest" else is_test_path
    return tuple(sorted(p for p in changed if not test(p)))


def production_diff(work: Path, base: str, changed, runner: str = "pytest") -> str | None:
    """base..HEAD diff restricted to changed production files (literal, sorted pathspecs).

    Test files never reach the mutant proposer, so adding or editing tests between retries
    leaves the prompt bytes unchanged. '' when no production file changed; None if git fails.
    """
    paths = production_files(changed, runner)
    if not paths:
        return ""
    d = git(work, "diff", "--no-renames", "--no-ext-diff", base, "HEAD", "--",
            *(f":(literal){p}" for p in paths))
    return d.out if d.ok else None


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


def edit_scope(text: str, spec: MutantSpec, allowed: frozenset[int]) -> str:
    """Compare complete affected lines, ignoring unchanged snippet context.

    Replacements/deletions must affect only allowed original lines. An insertion
    of whole lines must be adjacent to an allowed line in the original text.
    """
    start = text.index(spec.old)
    end = start + len(spec.old)
    left = text.rfind("\n", 0, start) + 1
    right = text.find("\n", end)
    right = len(text) if right == -1 else right + 1
    first = text.count("\n", 0, left) + 1
    # Split on LF, as Git does. Retain line endings so newline edits are visible.
    old = re.findall(r"[^\n]*\n|[^\n]+$", text[left:right])
    new = re.findall(r"[^\n]*\n|[^\n]+$", text[left:start] + spec.new + text[end:right])
    checks = []
    for kind, a, b, _, _ in SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        if kind == "equal":
            continue
        if kind == "insert":
            # The line before or after the insertion anchors it to the patch.
            checks.append(bool({first + a - 1, first + a} & allowed))
        else:
            checks.append(set(range(first + a, first + b)) <= allowed)
    if not any(checks):
        return "mutant does not touch lines the patch changed"
    if not all(checks):
        return "mutant also edits lines outside the patch"
    return ""


def node_syntax_error(path: str, text: str) -> bool:
    """True only when 'node --check' positively rejects the mutated JavaScript."""
    node = shutil.which("node")
    if node is None:
        return False
    tmp = None
    try:
        with tempfile.NamedTemporaryFile("w", suffix=PurePosixPath(path).suffix, delete=False,
                                         encoding="utf-8") as fh:
            fh.write(text)
            tmp = fh.name
        p = subprocess.run([node, "--check", tmp], capture_output=True, timeout=60, check=False,
                           stdin=subprocess.DEVNULL)
        return p.returncode == 1
    except (OSError, subprocess.TimeoutExpired, UnicodeEncodeError):
        return False
    finally:
        if tmp:
            Path(tmp).unlink(missing_ok=True)


def validate(spec: MutantSpec, production: frozenset[str], work: Path, touched, *,
             multilang: bool = False) -> str:
    """'' when the candidate may run, else why it is inadmissible."""
    p = PurePosixPath(spec.path)
    test = is_language_test_path if multilang else is_test_path
    if p.is_absolute() or ".." in p.parts or spec.path not in production or test(spec.path):
        return "not a production file changed by the patch"
    if multilang and is_lockfile(spec.path):
        return "lockfiles are not mutated"
    if not spec.old or len(spec.old) > MAX_SNIPPET or len(spec.new) > MAX_SNIPPET:
        return "empty or oversized snippet"
    target = work / spec.path
    try:
        data = target.read_bytes()
        if multilang and b"\0" in data:
            return "binary file"
        text = data.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return "file unreadable"
    n = text.count(spec.old)
    if n != 1:
        return f"'old' text occurs {n} times in {spec.path}, need exactly 1"
    why = edit_scope(text, spec, frozenset(touched(spec.path)))
    if why:
        return why
    if spec.path.endswith(".py"):
        try:
            ast.parse(text.replace(spec.old, spec.new))
        except (SyntaxError, ValueError):
            return "mutant is not valid Python"
    elif (multilang and spec.path.endswith(NODE_CHECKED)
          and node_syntax_error(spec.path, text.replace(spec.old, spec.new, 1))):
        return "mutant is not valid JavaScript"
    return ""


def _attempt(slot: int, spec: MutantSpec, work: Path, scratch: Path, test_cmd: str, original,
             timeout: float, runner: str = "pytest") -> MutantResult:
    copy = scratch / f"slot-{slot}"
    try:
        shutil.rmtree(copy, ignore_errors=True)
        shutil.copytree(work, copy, ignore=_COPY_IGNORE)
        (copy / ".tmp").mkdir()
        target = copy / spec.path
        target.write_text(target.read_text().replace(spec.old, spec.new))
        proc = run_tests(copy, test_cmd, {**os.environ, "TMPDIR": str(copy / ".tmp")},
                         changed=(spec.path,), timeout=timeout, runner=runner)
        if proc.ok:
            return MutantResult(spec, "survived")
        # "callfail": rc == 1, no collection/deselection problems, every case passed setup and
        # teardown, and every failing call was a non-import, non-syntax exception raised from
        # test code. Anything else (setup/teardown/collection/import errors, timeouts, rc != 1)
        # stays "incomplete" and is an error.
        if proc.outcome not in ("assertion", "production", "callfail"):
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
                max_mutants: int = MAX_MUTANTS, timeout: float = TEST_TIMEOUT,
                runner: str = "pytest") -> tuple[MutantResult, ...]:
    """Inadmissible and trivial specs are reported, not run; survivors/errors are rerun serially."""
    specs = list(specs)[: max(0, max_mutants)]
    multilang = runner != "pytest"
    test = is_language_test_path if multilang else is_test_path
    production = frozenset(p for p in changed if not test(p))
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
        why = ("duplicate of an earlier mutant" if key in seen
               else validate(spec, production, work, touched, multilang=multilang))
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
                                    timeout=timeout, runner=runner)
                    cases = run.cases if run.ok else frozenset()
                finally:
                    shutil.rmtree(control, ignore_errors=True)
            return cases

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        first = list(pool.map(lambda i: _attempt(i, specs[i], work, scratch, test_cmd, original, timeout, runner),
                              runnable))
    for i, r in zip(runnable, first):
        results[i] = (_attempt(i, specs[i], work, scratch, test_cmd, original, timeout, runner)
                      if r.status in ("survived", "error") else r)
    return tuple(r for r in results if r is not None)
