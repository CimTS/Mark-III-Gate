"""Bounded single-edit mutants: validated, applied to changed production files only, run in copies.

A candidate is run only if it edits a production file the patch changed, its 'old' text occurs
exactly once, its actual edits stay on patch-touched lines (insertions may border them), it is
not comment- or whitespace-only, and (for Python files) the mutated file still parses. Survivors and errors
are rerun serially before they count.
"""
from __future__ import annotations

import ast
import os
import re
import shutil
import subprocess
import tempfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path, PurePosixPath

from mark_skeptic.models import MAX_MUTANTS, MutantResult, MutantSpec
from mark_skeptic.proc import git
from mark_skeptic.red_first import TEST_TIMEOUT, run_tests
from mark_skeptic.sandbox import (
    clear_slot_node_modules,
    linked_node_modules,
    record_slot_node_modules,
    unlink_node_modules,
)
from mark_skeptic.scope import is_lockfile, is_test_file

MAX_WORKERS = 4
MAX_WORKERS_LIMIT = 16
SERIAL_RUNNERS = frozenset({"unity", "unreal"})


def default_mutant_workers(runner: str) -> int:
    """Heavy shared-state engine runners default to serial execution; others run in parallel."""
    return 1 if runner in SERIAL_RUNNERS else MAX_WORKERS
MAX_SNIPPET = 4000
_COPY_IGNORE = shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache", ".godot", "Library", "Temp", "Logs")
NODE_CHECKED = (".js", ".mjs", ".cjs")
_GODOT_UNRESOLVED_CONTEXT_RE = re.compile(
    r"Preload file\b|res://|Could not find base class\b|Could not find type\b"
    r"|Could not resolve\b|not declared in the current scope\b"
    r"|Cannot infer the type\b|inferred from a Variant value\b"
    r"|Cannot load\b|Could not find class\b",
    re.IGNORECASE,
)
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)


def production_files(changed, runner: str = "pytest", *,
                     test_globs: tuple[str, ...] = ()) -> tuple[str, ...]:
    """Changed non-test, non-lockfile files, sorted: the same classification run_mutants validates against."""
    multilang = runner != "pytest"
    return tuple(sorted(
        p for p in changed
        if not is_test_file(p, multilang=multilang, test_globs=test_globs) and not is_lockfile(p)
    ))


def is_delete_only_production(work: Path, changed, runner: str = "pytest", *,
                              test_globs: tuple[str, ...] = ()) -> bool:
    """True when at least one production file changed and every changed production file is deleted at HEAD."""
    paths = production_files(changed, runner, test_globs=test_globs)
    return bool(paths) and all(not os.path.lexists(work / p) for p in paths)


def production_diff(work: Path, base: str, changed, runner: str = "pytest", *,
                    test_globs: tuple[str, ...] = ()) -> str | None:
    """base..HEAD diff restricted to surviving changed production files (literal, sorted pathspecs).

    Test files, lockfiles, and files deleted at HEAD never reach the mutant proposer, so adding or
    editing tests between retries leaves the prompt bytes unchanged and deleted files are never mutated.
    '' when no surviving production file changed; None if git fails.
    """
    paths = tuple(
        p for p in production_files(changed, runner, test_globs=test_globs)
        if os.path.lexists(work / p)
    )
    if not paths:
        return ""
    d = git(work, "diff", "--no-renames", "--no-ext-diff", base, "HEAD", "--",
            *(f":(literal){p}" for p in paths))
    return d.out if d.ok else None


_HASH_COMMENT_EXTS = frozenset({
    ".py", ".pyi", ".pyw", ".gd",
    ".sh", ".bash", ".zsh", ".ksh", ".fish",
    ".yml", ".yaml",
    ".rb", ".rake", ".gemspec",
    ".pl", ".pm", ".r", ".toml", ".ini", ".cfg", ".conf",
    ".mk", ".cmake", ".dockerfile", ".nix", ".ex", ".exs", ".cr", ".nim", ".ps1", ".awk", ".tcl",
})
_HASH_COMMENT_NAMES = frozenset({
    "makefile", "gnumakefile", "dockerfile", "containerfile",
    "rakefile", "gemfile", "vagrantfile", "brewfile", "procfile", "justfile",
})
_SHELL_EXTS = frozenset({".sh", ".bash", ".zsh", ".ksh", ".fish"})
_YAML_EXTS = frozenset({".yml", ".yaml"})
_SLASH_COMMENT_EXTS = frozenset({
    ".js", ".mjs", ".cjs", ".jsx", ".ts", ".mts", ".cts", ".tsx",
    ".c", ".h", ".cc", ".cpp", ".cxx", ".hh", ".hpp", ".hxx", ".inl", ".m", ".mm",
    ".rs", ".go",
    ".java", ".kt", ".kts", ".scala", ".groovy", ".gradle",
    ".cs", ".swift", ".dart", ".zig", ".php",
    ".scss", ".less", ".glsl", ".wgsl", ".hlsl", ".gdshader",
    ".proto", ".jsonc", ".v", ".sv", ".sol",
})
_SLASH_COMMENT_NAMES = frozenset({"jenkinsfile"})
_BLOCK_ONLY_EXTS = frozenset({".css"})
_SINGLE_QUOTE_STRING_EXTS = frozenset({
    ".py", ".pyi", ".pyw", ".gd",
    ".sh", ".bash", ".zsh", ".ksh", ".fish",
    ".yml", ".yaml",
    ".rb", ".rake", ".gemspec",
    ".pl", ".pm", ".r", ".toml", ".nix", ".ps1", ".awk",
    ".js", ".mjs", ".cjs", ".jsx", ".ts", ".mts", ".cts", ".tsx",
    ".php", ".dart", ".groovy", ".gradle",
    ".css", ".scss", ".less",
})
_NO_ESCAPE_SINGLE_QUOTE_EXTS = frozenset({".sh", ".bash", ".zsh", ".ksh", ".fish", ".toml"})
_TRIPLE_DOUBLE_EXTS = frozenset({
    ".py", ".pyi", ".pyw", ".gd", ".java", ".kt", ".kts", ".scala", ".swift", ".dart", ".groovy", ".toml",
})
_TRIPLE_SINGLE_EXTS = frozenset({".py", ".pyi", ".pyw", ".gd", ".dart", ".groovy", ".toml"})
_BACKTICK_STRING_EXTS = frozenset({".js", ".mjs", ".cjs", ".jsx", ".ts", ".mts", ".cts", ".tsx", ".go"})
_NO_ESCAPE_BACKTICK_EXTS = frozenset({".go"})
_DOUBLED_OPS = frozenset("+-&|<>/*=:")


def _is_word_char(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


def _scan_rust_raw_string(text: str, i: int) -> int:
    """If text[i:] begins a Rust raw string (r#*"..."#* / br / cr), return end index, else -1."""
    n = len(text)
    if i > 0 and _is_word_char(text[i - 1]):
        return -1
    j = i
    if text[j] in ("b", "c") and j + 1 < n and text[j + 1] == "r":
        j += 2
    elif text[j] == "r":
        j += 1
    else:
        return -1
    hashes = 0
    while j < n and text[j] == "#":
        hashes += 1
        j += 1
    if j >= n or text[j] != '"':
        return -1
    closing = '"' + "#" * hashes
    end = text.find(closing, j + 1)
    return n if end == -1 else end + len(closing)


def _scan_char_literal(text: str, i: int) -> int:
    """If text[i:] begins a C/Rust/Go/Java-style char literal ('a', '\\n', '\\''), return end index, else -1."""
    n = len(text)
    if i + 2 < n and text[i + 1] not in ("\\", "'", "\n") and text[i + 2] == "'":
        return i + 3
    if i + 1 < n and text[i + 1] == "\\":
        j = i + 2
        if j < n and text[j] != "\n":
            j += 1
        while j < n and j - i <= 12 and text[j] not in ("'", "\n"):
            j += 1
        if j < n and text[j] == "'":
            return j + 1
    return -1


def _normalize_code(text: str, path: str = "") -> str:
    """Strip comments and non-semantic whitespace while preserving string literals verbatim."""
    p = PurePosixPath(path)
    ext = p.suffix.lower()
    name = p.name.lower()
    hash_comment = ext in _HASH_COMMENT_EXTS or name in _HASH_COMMENT_NAMES
    slash_comment = ext in _SLASH_COMMENT_EXTS or name in _SLASH_COMMENT_NAMES
    block_comment = slash_comment or ext in _BLOCK_ONLY_EXTS
    single_quote_string = ext in _SINGLE_QUOTE_STRING_EXTS
    triple_double = ext in _TRIPLE_DOUBLE_EXTS
    triple_single = ext in _TRIPLE_SINGLE_EXTS
    backtick_string = ext in _BACKTICK_STRING_EXTS
    no_escape_backtick = ext in _NO_ESCAPE_BACKTICK_EXTS
    no_escape_single = ext in _NO_ESCAPE_SINGLE_QUOTE_EXTS

    out: list[str] = []
    last_char = ""
    pending_ws = False

    def emit(segment: str) -> None:
        nonlocal last_char, pending_ws
        if not segment:
            return
        if pending_ws and last_char:
            first = segment[0]
            if (_is_word_char(last_char) and _is_word_char(first)) or (
                last_char == first and last_char in _DOUBLED_OPS
            ):
                out.append(" ")
        out.append(segment)
        last_char = segment[-1]
        pending_ws = False

    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch.isspace():
            pending_ws = True
            i += 1
            continue
        if ext == ".rs" and ch in ("r", "b", "c"):
            end = _scan_rust_raw_string(text, i)
            if end != -1:
                emit(text[i:end])
                i = end
                continue
        if ext == ".cs" and text[i:i + 2] == '@"':
            j = i + 2
            while j < n:
                if text[j] == '"':
                    if j + 1 < n and text[j + 1] == '"':
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            emit(text[i:j])
            i = j
            continue
        if triple_double and text[i:i + 3] == '"""':
            j = i + 3
            while j < n:
                if text[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if text[j:j + 3] == '"""':
                    j += 3
                    break
                j += 1
            emit(text[i:j])
            i = j
            continue
        if triple_single and text[i:i + 3] == "'''":
            j = i + 3
            while j < n:
                if ext != ".toml" and text[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if text[j:j + 3] == "'''":
                    j += 3
                    break
                j += 1
            emit(text[i:j])
            i = j
            continue
        if ch == '"':
            j = i + 1
            while j < n:
                if text[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if text[j] == '"':
                    j += 1
                    break
                j += 1
            emit(text[i:j])
            i = j
            continue
        if ch == "'":
            if single_quote_string:
                j = i + 1
                while j < n:
                    if ext in _YAML_EXTS:
                        if text[j] == "'":
                            if j + 1 < n and text[j + 1] == "'":
                                j += 2
                                continue
                            j += 1
                            break
                    elif no_escape_single:
                        if text[j] == "'":
                            j += 1
                            break
                    else:
                        if text[j] == "\\" and j + 1 < n:
                            j += 2
                            continue
                        if text[j] == "'":
                            j += 1
                            break
                    j += 1
                emit(text[i:j])
                i = j
                continue
            end = _scan_char_literal(text, i)
            if end != -1:
                emit(text[i:end])
                i = end
                continue
        if backtick_string and ch == "`":
            j = i + 1
            while j < n:
                if not no_escape_backtick and text[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if text[j] == "`":
                    j += 1
                    break
                j += 1
            emit(text[i:j])
            i = j
            continue
        if slash_comment and text[i:i + 2] == "//":
            nl = text.find("\n", i + 2)
            i = n if nl == -1 else nl + 1
            pending_ws = True
            continue
        if block_comment and text[i:i + 2] == "/*":
            if ext == ".rs":
                depth = 1
                j = i + 2
                while j < n and depth > 0:
                    if text[j:j + 2] == "/*":
                        depth += 1
                        j += 2
                    elif text[j:j + 2] == "*/":
                        depth -= 1
                        j += 2
                    else:
                        j += 1
                i = j
            else:
                end = text.find("*/", i + 2)
                i = n if end == -1 else end + 2
            pending_ws = True
            continue
        if ch == "#" and (hash_comment or (ext == ".php" and text[i:i + 2] != "#[")):
            if ext in _YAML_EXTS:
                is_comment = i == 0 or text[i - 1].isspace()
            elif ext in _SHELL_EXTS:
                is_comment = i == 0 or text[i - 1].isspace() or text[i - 1] in ";|&()"
            else:
                is_comment = True
            if is_comment:
                nl = text.find("\n", i + 1)
                i = n if nl == -1 else nl + 1
                pending_ws = True
                continue
        emit(ch)
        i += 1
    return "".join(out)


def is_trivial(spec: MutantSpec) -> bool:
    """Comment-only or whitespace-only edits cannot change behaviour."""
    if spec.old == spec.new:
        return True
    return _normalize_code(spec.old, spec.path) == _normalize_code(spec.new, spec.path)


def touched_lines(work: Path, base: str, path: str) -> frozenset[int]:
    """Post-patch line numbers the patch added or changed in path (a deletion marks its neighbours)."""
    d = git(work, "diff", "-U0", "--no-renames", "--no-ext-diff", "--no-textconv",
            base, "HEAD", "--", f":(literal){path}")
    if not d.ok:
        raise RuntimeError("cannot determine patch-touched lines")
    lines: set[int] = set()
    for start, count in _HUNK.findall(d.out):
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


def _godot_check_script(godot: str, path: str, text: str) -> tuple[int, list[str], str] | None:
    try:
        with tempfile.TemporaryDirectory(prefix="mark-gd-check-") as td:
            td_path = Path(td)
            name = PurePosixPath(path).name or "check.gd"
            if not name.lower().endswith(".gd"):
                name += ".gd"
            script_path = td_path / name
            script_path.write_text(text, encoding="utf-8")
            env = {
                **os.environ,
                "XDG_CONFIG_HOME": str(td_path / "xdg_config"),
                "XDG_DATA_HOME": str(td_path / "xdg_data"),
            }
            p = subprocess.run(
                [godot, "--headless", "--check-only", "--script", str(script_path)],
                capture_output=True, text=True, errors="replace", timeout=30, check=False,
                stdin=subprocess.DEVNULL, env=env,
            )
    except (OSError, subprocess.TimeoutExpired, UnicodeEncodeError):
        return None
    combined = (p.stdout or "") + "\n" + (p.stderr or "")
    return p.returncode, re.findall(r"Parse Error:\s*(.+)", combined), combined


def godot_syntax_error(path: str, text: str, *, baseline_text: str | None = None) -> bool:
    """True only when 'godot --headless --check-only --script' positively reports a GDScript syntax error."""
    godot = shutil.which("godot") or shutil.which("godot4")
    if godot is None:
        return False
    checked = _godot_check_script(godot, path, text)
    if checked is None or checked[0] == 0:
        return False
    _, parse_errors, combined = checked
    if parse_errors:
        # Ignore unresolved project-context errors and, when given, errors already present in the baseline.
        real_errors = [err for err in parse_errors if not _GODOT_UNRESOLVED_CONTEXT_RE.search(err)]
        if not real_errors:
            return False
        if baseline_text is not None:
            base = _godot_check_script(godot, path, baseline_text)
            if base is not None:
                base_real = [err for err in base[1] if not _GODOT_UNRESOLVED_CONTEXT_RE.search(err)]
                return bool(Counter(real_errors) - Counter(base_real))
        return True
    return (
        "Failed to load script" in combined
        and "Parse error" in combined
        and not _GODOT_UNRESOLVED_CONTEXT_RE.search(combined)
    )


def _safe_mutant_target(root: Path, rel_path: str) -> Path | None:
    """Resolve rel_path under root, rejecting symlinks on any component or escapes outside root."""
    p = PurePosixPath(rel_path)
    if p.is_absolute() or ".." in p.parts or not p.parts:
        return None
    root_real = root.resolve()
    cur = root
    for part in p.parts:
        cur = cur / part
        if cur.is_symlink():
            return None
    try:
        resolved = cur.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if not resolved.is_relative_to(root_real) or not resolved.is_file():
        return None
    return cur


def validate(spec: MutantSpec, production: frozenset[str], work: Path, touched, *,
             multilang: bool = False, test_globs: tuple[str, ...] = ()) -> str:
    """'' when the candidate may run, else why it is inadmissible."""
    p = PurePosixPath(spec.path)
    if p.is_absolute() or ".." in p.parts:
        return "not a production file changed by the patch"
    if is_lockfile(spec.path):
        return "lockfiles are not mutated"
    if spec.path not in production or is_test_file(spec.path, multilang=multilang, test_globs=test_globs):
        return "not a production file changed by the patch"
    if not spec.old or len(spec.old) > MAX_SNIPPET or len(spec.new) > MAX_SNIPPET:
        return "empty or oversized snippet"
    target = _safe_mutant_target(work, spec.path)
    if target is None:
        return "symlinked or out-of-tree production file" if os.path.lexists(work / spec.path) else "file unreadable"
    try:
        data = target.read_bytes()
        if b"\0" in data:
            return "binary file"
        text = data.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return "file unreadable"
    # str.count skips overlapping matches. Both ends must find the same occurrence.
    first = text.find(spec.old)
    if first < 0 or first != text.rfind(spec.old):
        count = "0" if first < 0 else "multiple"
        return f"'old' text occurs {count} times in {spec.path}, need exactly 1"
    why = edit_scope(text, spec, frozenset(touched(spec.path)))
    if why:
        return why
    if spec.path.endswith(".py"):
        try:
            ast.parse(text.replace(spec.old, spec.new, 1))
        except (SyntaxError, ValueError):
            return "mutant is not valid Python"
    elif (multilang and spec.path.endswith(NODE_CHECKED)
          and node_syntax_error(spec.path, text.replace(spec.old, spec.new, 1))):
        return "mutant is not valid JavaScript"
    elif (multilang and spec.path.endswith(".gd")
          and godot_syntax_error(spec.path, text.replace(spec.old, spec.new, 1), baseline_text=text)):
        return "mutant is not valid GDScript"
    return ""


def _clean_slot(path: Path, linked: tuple[str, ...]) -> None:
    clear_slot_node_modules(path)
    unlink_node_modules(path, linked)
    shutil.rmtree(path, ignore_errors=True)


@dataclass(frozen=True)
class _PendingKill:
    spec: MutantSpec
    cases: frozenset[str]


def _resolve_kill(pending: _PendingKill, original) -> MutantResult:
    res = original()
    baseline, detail = res if isinstance(res, tuple) else (res, "")
    if not baseline:
        return MutantResult(pending.spec, "error", detail or "unmodified control run did not pass")
    if pending.cases != baseline:
        return MutantResult(pending.spec, "error", "mutant lacks a matching clean test collection")
    return MutantResult(pending.spec, "killed")


def _run_slot(slot: int, spec: MutantSpec, work: Path, scratch: Path, test_cmd: str,
              timeout: float, runner: str = "pytest", *, build_cmd: str | None = None,
              build_timeout: float | None = None, junit_dir: str | None = None,
              nunit_xml: str | None = None, engine_dir: str | None = None,
              production_paths: tuple[str, ...] | None = None) -> MutantResult | _PendingKill:
    copy = scratch / f"slot-{slot}"
    slot_tmp = scratch / f"slot-{slot}-tmp"
    linked = linked_node_modules(work)
    try:
        _clean_slot(copy, linked)
        shutil.rmtree(slot_tmp, ignore_errors=True)
        shutil.copytree(work, copy, symlinks=True, ignore=_COPY_IGNORE)
        record_slot_node_modules(copy, linked)
        slot_tmp.mkdir()
        target = _safe_mutant_target(copy, spec.path)
        if target is None:
            return MutantResult(spec, "error", "symlinked or out-of-tree production file")
        text = target.read_bytes().decode("utf-8")
        mutated = text.replace(spec.old, spec.new, 1)
        target.write_bytes(mutated.encode("utf-8"))
        proc = run_tests(copy, test_cmd, {**os.environ, "TMPDIR": str(slot_tmp)},
                         changed=production_paths if production_paths is not None else (spec.path,),
                         timeout=timeout, runner=runner,
                         build_cmd=build_cmd, build_timeout=build_timeout, junit_dir=junit_dir,
                         nunit_xml=nunit_xml, engine_dir=engine_dir)
        if proc.ok:
            # The unique snippet may include unchanged context before the actual edit.
            prefix = os.path.commonprefix((spec.old, spec.new))
            line = text.count("\n", 0, text.index(spec.old) + len(prefix)) + 1
            return MutantResult(spec, "survived", line=line)
        # "callfail": rc == 1, no collection/deselection problems, every case passed setup and
        # teardown, and every failing call was a non-import, non-syntax exception raised from
        # test code (or a post-build fatal crash signal in generic_observer). Anything else
        # (setup/teardown/collection/import/build errors, timeouts, rc != 1) stays "incomplete".
        if proc.outcome not in ("assertion", "production", "callfail"):
            return MutantResult(spec, "error", f"no completed behavioral failure (rc={proc.rc})")
        return _PendingKill(spec, proc.cases)
    except (OSError, UnicodeDecodeError) as exc:
        return MutantResult(spec, "error", f"{type(exc).__name__}")
    finally:
        _clean_slot(copy, linked)
        shutil.rmtree(slot_tmp, ignore_errors=True)


def _attempt(slot: int, spec: MutantSpec, work: Path, scratch: Path, test_cmd: str, original,
             timeout: float, runner: str = "pytest", *, build_cmd: str | None = None,
             build_timeout: float | None = None, junit_dir: str | None = None,
             nunit_xml: str | None = None, engine_dir: str | None = None,
             production_paths: tuple[str, ...] | None = None) -> MutantResult:
    outcome = _run_slot(slot, spec, work, scratch, test_cmd, timeout, runner,
                        build_cmd=build_cmd, build_timeout=build_timeout, junit_dir=junit_dir,
                        nunit_xml=nunit_xml, engine_dir=engine_dir,
                        production_paths=production_paths)
    return _resolve_kill(outcome, original) if isinstance(outcome, _PendingKill) else outcome


def run_mutants(specs, changed, work: Path, scratch: Path, test_cmd: str, base: str, *,
                max_mutants: int = MAX_MUTANTS, timeout: float = TEST_TIMEOUT,
                runner: str = "pytest", test_globs: tuple[str, ...] = (),
                build_cmd: str | None = None, build_timeout: float | None = None,
                junit_dir: str | None = None, nunit_xml: str | None = None,
                engine_dir: str | None = None,
                mutant_workers: int | None = None) -> tuple[MutantResult, ...]:
    """Inadmissible and trivial specs are reported, not run; survivors/errors are rerun serially."""
    specs = list(specs)[: max(0, max_mutants)]
    multilang = runner != "pytest"
    production = frozenset(production_files(changed, runner, test_globs=test_globs))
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
               else validate(spec, production, work, touched, multilang=multilang, test_globs=test_globs))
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
    control_tmp = scratch / "unmodified-tmp"
    linked = linked_node_modules(work)
    cases: frozenset[str] | None = None
    phase_failed = False
    failure_detail = "unmodified control run did not pass"

    def original() -> tuple[frozenset[str], str]:
        # Pay for one pristine control only when a kill would be credited, and always run serially.
        nonlocal cases, phase_failed, failure_detail
        if cases:
            return cases, ""
        if phase_failed:
            return frozenset(), failure_detail
        try:
            _clean_slot(control, linked)
            shutil.rmtree(control_tmp, ignore_errors=True)
            shutil.copytree(work, control, symlinks=True, ignore=_COPY_IGNORE)
            record_slot_node_modules(control, linked)
            control_tmp.mkdir()
            run = run_tests(control, test_cmd, {**os.environ, "TMPDIR": str(control_tmp)},
                            timeout=timeout, runner=runner, build_cmd=build_cmd,
                            build_timeout=build_timeout, junit_dir=junit_dir,
                            nunit_xml=nunit_xml, engine_dir=engine_dir)
        except OSError as exc:
            phase_failed = True
            failure_detail = f"unmodified control run did not pass ({type(exc).__name__})"
            return frozenset(), failure_detail
        finally:
            _clean_slot(control, linked)
            shutil.rmtree(control_tmp, ignore_errors=True)
        if run.ok and run.cases:
            cases = run.cases
            return cases, ""
        phase_failed = True
        if run.outcome == "pass" and not run.cases:
            failure_detail = f"unmodified control run did not pass (rc={run.rc}, no cases recorded)"
        else:
            failure_detail = f"unmodified control run did not pass (rc={run.rc}, {run.outcome})"
        return frozenset(), failure_detail

    requested = default_mutant_workers(runner) if mutant_workers is None else int(mutant_workers)
    workers = max(1, min(MAX_WORKERS_LIMIT, requested))
    production_paths = tuple(sorted(production))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        raw_first = list(pool.map(
            lambda i: _run_slot(i, specs[i], work, scratch, test_cmd, timeout, runner,
                                build_cmd=build_cmd, build_timeout=build_timeout, junit_dir=junit_dir,
                                nunit_xml=nunit_xml, engine_dir=engine_dir,
                                production_paths=production_paths),
            runnable,
        ))
    first = [
        _resolve_kill(item, original) if isinstance(item, _PendingKill) else item
        for item in raw_first
    ]
    if not cases:
        phase_failed = False
    for i, r in zip(runnable, first):
        results[i] = (
            _attempt(i, specs[i], work, scratch, test_cmd, original, timeout, runner,
                     build_cmd=build_cmd, build_timeout=build_timeout, junit_dir=junit_dir,
                     nunit_xml=nunit_xml, engine_dir=engine_dir,
                     production_paths=production_paths)
            if r.status in ("survived", "error") else r
        )
    return tuple(r for r in results if r is not None)
