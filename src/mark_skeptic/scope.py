"""Test-path classification and the strict declared-scope check."""
from __future__ import annotations

from collections.abc import Iterable
from fnmatch import fnmatchcase
from pathlib import PurePosixPath

from mark_skeptic.models import ScopeResult

TEST_DIRS = ("tests", "test")
LANG_TEST_DIRS = ("tests", "test", "__tests__")
JAVA_TEST_SUFFIXES = ("Test.java", "Tests.java", "IT.java")
LOCKFILES = frozenset({"package-lock.json", "yarn.lock", "pnpm-lock.yaml", "cargo.lock", "poetry.lock",
                       "uv.lock", "go.sum", "composer.lock", "gemfile.lock", "pipfile.lock",
                       "gradle.lockfile"})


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


def is_language_test_path(path: str) -> bool:
    """Cross-language test file: tests/__tests__ dirs, Java test sources, test_* names, *.test.*, *.spec.*, *_test.go."""
    p = PurePosixPath(path)
    name = p.name.lower()
    return (is_test_path(path) or is_java_test_path(path)
            or any(part in LANG_TEST_DIRS for part in p.parts[:-1])
            or ".test." in name or ".spec." in name or name.endswith("_test.go"))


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
