"""Test-path classification and the strict declared-scope check."""
from __future__ import annotations

from collections.abc import Iterable
from fnmatch import fnmatchcase
from pathlib import PurePosixPath

from mark_skeptic.models import ScopeResult

TEST_DIRS = ("tests", "test")
LANG_TEST_DIRS = frozenset({
    "tests", "test", "__tests__", "testdata", "spec", "specs",
    "unittests", "unit_tests", "e2e",
})
GODOT_TEST_DIRS = LANG_TEST_DIRS | frozenset({"gdunit", "gdunit4", "gut"})
UNITY_TEST_DIRS = LANG_TEST_DIRS | frozenset({"editmode", "playmode"})
LANG_TEST_DIR_SUFFIXES = (".tests", ".test", ".unittests", ".integrationtests")
_LANG_TEST_STEM_SUFFIXES = ("_test", "_tests", "_spec", "_specs")
_LANG_TEST_INFIXES = (".test.", ".spec.", ".tests.", ".cy.")
_CAMEL_TEST_SUFFIXES = ("Test", "Tests", "Spec", "Specs")
JAVA_TEST_SUFFIXES = ("Test.java", "Tests.java", "IT.java")
LOCKFILES = frozenset({
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "cargo.lock", "poetry.lock",
    "uv.lock", "go.sum", "composer.lock", "gemfile.lock", "pipfile.lock",
    "gradle.lockfile", "packages.lock.json", "packages-lock.json", "bun.lock", "bun.lockb",
    "flake.lock", "pubspec.lock", "mix.lock", "podfile.lock",
})


def is_test_path(path: str) -> bool:
    """Test code, never production: test directories, test_*.py, *_test.py and conftest.py."""
    p = PurePosixPath(path)
    return (any(part in TEST_DIRS for part in p.parts[:-1]) or p.name.startswith("test_")
            or p.name.endswith("_test.py") or p.name == "conftest.py")


def is_java_test_path(path: str) -> bool:
    """Conventional Java test sources: src/test/java, src/it/java, *Test.java, *Tests.java, *IT.java, Test*.java."""
    p = PurePosixPath(path)
    if not p.name.endswith(".java"):
        return False
    parts = p.parts[:-1]
    if any(part in TEST_DIRS for part in parts):
        return True
    if any(parts[i:i + 2] == ("src", "it") for i in range(len(parts) - 1)):
        return True
    return p.name.endswith(JAVA_TEST_SUFFIXES) or p.name.startswith("Test")


def is_godot_test_path(path: str) -> bool:
    """Godot GDScript project tests: .gd in test/gdunit/gut dirs or test_*.gd / *_test.gd, excluding addons/."""
    p = PurePosixPath(normalize(path))
    if p.suffix.lower() != ".gd":
        return False
    parts_low = tuple(part.lower() for part in p.parts[:-1])
    if "addons" in parts_low:
        return False
    if any(part in GODOT_TEST_DIRS or part.endswith(LANG_TEST_DIR_SUFFIXES) for part in parts_low):
        return True
    name_low = p.name.lower()
    stem_low = p.stem.lower()
    return (name_low.startswith("test_")
            or stem_low.endswith(_LANG_TEST_STEM_SUFFIXES)
            or any(inf in name_low for inf in _LANG_TEST_INFIXES))


def is_unity_test_path(path: str) -> bool:
    """Unity C# tests: .cs in Tests/Test/EditMode/PlayMode dirs or *Tests.cs / *Test.cs / Test*.cs."""
    p = PurePosixPath(normalize(path))
    if p.suffix.lower() != ".cs":
        return False
    parts_low = tuple(part.lower() for part in p.parts[:-1])
    if any(part in UNITY_TEST_DIRS or part.endswith(LANG_TEST_DIR_SUFFIXES) for part in parts_low):
        return True
    name_low = p.name.lower()
    if name_low.startswith("test_") or any(inf in name_low for inf in _LANG_TEST_INFIXES):
        return True
    stem = p.stem
    stem_low = stem.lower()
    if stem_low.endswith(_LANG_TEST_STEM_SUFFIXES):
        return True
    if any(len(stem) > len(suf) and stem.endswith(suf) for suf in _CAMEL_TEST_SUFFIXES):
        return True
    return len(stem) > 4 and stem.startswith("Test") and stem[4].isupper()


def _matches_test_globs(path: str, test_globs: Iterable[str]) -> bool | None:
    globs = tuple(normalize(g) for g in test_globs if g.strip())
    if not globs:
        return None
    norm = normalize(path)
    return any(fnmatchcase(norm, g) for g in globs)


def is_language_test_path(path: str, test_globs: Iterable[str] = ()) -> bool:
    """Cross-language test file classification; non-empty test_globs overrides heuristics."""
    matched = _matches_test_globs(path, test_globs)
    if matched is not None:
        return matched
    norm = normalize(path)
    low_norm = norm.lower()
    if low_norm.endswith(".gd.uid"):
        return is_godot_test_path(norm[:-4])
    if low_norm.endswith(".cs.meta"):
        return is_unity_test_path(norm[:-5])
    p = PurePosixPath(norm)
    if p.suffix.lower() == ".gd":
        return is_godot_test_path(path)
    if is_test_path(path) or is_java_test_path(path) or is_unity_test_path(path):
        return True
    for part in p.parts[:-1]:
        low = part.lower()
        if low in LANG_TEST_DIRS or low.endswith(LANG_TEST_DIR_SUFFIXES):
            return True
    name_low = p.name.lower()
    if name_low.startswith("test_") or any(inf in name_low for inf in _LANG_TEST_INFIXES):
        return True
    stem = p.stem
    stem_low = stem.lower()
    if stem_low.endswith(_LANG_TEST_STEM_SUFFIXES):
        return True
    if any(len(stem) > len(suf) and stem.endswith(suf) for suf in _CAMEL_TEST_SUFFIXES):
        return True
    if len(stem) > 2 and stem.endswith("IT") and any(ch.islower() for ch in stem[:-2]):
        return True
    return len(stem) > 4 and stem.startswith("Test") and stem[4].isupper()


def is_test_file(path: str, *, multilang: bool = False, test_globs: Iterable[str] = ()) -> bool:
    """Classify a repo-relative path as test code; non-empty test_globs overrides heuristics."""
    matched = _matches_test_globs(path, test_globs)
    if matched is not None:
        return matched
    return is_language_test_path(path) if multilang else is_test_path(path)


def is_lockfile(path: str) -> bool:
    return PurePosixPath(path).name.lower() in LOCKFILES


def normalize(path: str) -> str:
    p = path.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def check(changed: Iterable[str], allowed_files: Iterable[str] = (),
          allowed_globs: Iterable[str] = ()) -> ScopeResult:
    """Every changed path must be an allowed file or match an allowed glob (fnmatch, '*' crosses '/')."""
    files = {normalize(f) for f in allowed_files if f.strip()}
    globs = tuple(normalize(g) for g in allowed_globs if g.strip())
    if not files and not globs:
        return ScopeResult(False)
    stray = tuple(sorted(p for p in changed
                         if p not in files and not any(fnmatchcase(p, g) for g in globs)))
    return ScopeResult(True, stray)
