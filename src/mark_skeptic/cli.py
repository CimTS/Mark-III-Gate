"""mark-skeptic: the Mark III command line.

Exit codes: 0 REAL, 1 WEAK, 2 SUSPICIOUS, 3 preflight / infrastructure / usage error.
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import os
import shlex
import shutil
import signal
import sys
import threading
from pathlib import Path, PurePosixPath

from mark_skeptic import (
    DISPLAY_NAME,
    __version__,
    gate,
    llm,
    mutants,
    preflight,
    red_first,
    sandbox,
    scope,
    source_hygiene,
    token_usage,
)
from mark_skeptic.evidence import DEFAULT_PYTHON
from mark_skeptic.models import EXIT_CODES, Evidence, GateResult, IdentityResult, LlmStatus, RedFirstResult, Report
from mark_skeptic.report import report_name, write_report
from mark_skeptic.verdict import RAN, decide

RUNNERS = ("auto", "pytest", "node", "java", "godot", "unity", "unreal", "ctest", "junit", "tap", "generic")
NODE_TEST_SUFFIXES = (".test.mjs", ".test.js", ".test.cjs")
JAVA_CMD_NAMES = frozenset({"gradle", "gradlew", "gradlew.bat", "mvn", "mvnw", "mvnw.cmd"})
JAVA_GRADLE_MARKERS = ("gradlew", "build.gradle", "build.gradle.kts")
JAVA_MAVEN_MARKERS = ("mvnw", "pom.xml")
GODOT_CMD_NAMES = frozenset({"godot", "godot4", "gdtest.sh", "run_gd_tests.sh"})
GODOT_WRAPPERS = ("tools/gdtest.sh", "tools/run_gd_tests.sh")
UNITY_CMD_NAMES = frozenset({"unity", "unity-editor", "unity.exe"})
UNITY_WRAPPERS = ("tools/unity-test.sh", "tools/run_unity_tests.sh", "tools/test_unity.sh")
CTEST_CMD_NAMES = frozenset({"ctest", "ctest.exe"})
_SHELL_WRAPPERS = frozenset({"bash", "sh", "zsh", "env"})


def _mutant_workers(value: str) -> int:
    try:
        n = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid integer value: {value!r}") from exc
    if not 1 <= n <= mutants.MAX_WORKERS_LIMIT:
        raise argparse.ArgumentTypeError(f"must be between 1 and {mutants.MAX_WORKERS_LIMIT}")
    return n

EPILOG = """exit codes: 0 REAL, 1 WEAK, 2 SUSPICIOUS, 3 preflight/infrastructure/usage error

examples:
  mark-skeptic --base origin/main --head HEAD --allowed-globs 'src/*' 'tests/*' \\
      --llm-url http://localhost:11434 --llm-model qwen2.5-coder:14b
  mark-skeptic --base origin/main --patch fix.patch --no-llm --allow-deterministic-only
  mark-skeptic --base origin/main --head HEAD --runner java --test-cmd './gradlew test --rerun-tasks' \\
      --allowed-globs 'src/*' --no-llm --allow-deterministic-only
"""


class _Parser(argparse.ArgumentParser):
    def error(self, message):  # usage errors are exit 3, never confused with SUSPICIOUS (2)
        self.print_usage(sys.stderr)
        self.exit(3, f"{self.prog}: error: {message}\n")


def build_parser() -> argparse.ArgumentParser:
    env = os.environ.get
    p = _Parser(prog="mark-skeptic",
                description=f"{DISPLAY_NAME}: independently verify a patch before you merge it. "
                            "Scratch clone at base, strict file scope, verified red-first, "
                            "full-suite gate, optional LLM mutation testing, deterministic verdict.",
                epilog=EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version=f"mark-skeptic {__version__} ({DISPLAY_NAME})")
    c = p.add_argument_group("candidate")
    c.add_argument("--repo", default=".", help="local git repository to verify (read only; default: .)")
    c.add_argument("--deps-repo", default=None, metavar="DIR",
                   help="optional source repository root to expose untracked node_modules from "
                        "when --repo is an isolated worktree without dependencies")
    c.add_argument("--base", required=True, help="base commit/ref the candidate applies to")
    src = c.add_mutually_exclusive_group()
    src.add_argument("--head", help="candidate commit/ref; verifies the base..head diff (default: HEAD)")
    src.add_argument("--patch", help="candidate patch file (git format-patch mbox or plain git diff)")
    s = p.add_argument_group("scope")
    s.add_argument("--allowed-files", nargs="+", action="extend", default=[], metavar="PATH",
                   help="files the candidate may change (exact repo-relative paths)")
    s.add_argument("--allowed-globs", nargs="+", action="extend", default=[], metavar="GLOB",
                   help="fnmatch globs the candidate may change ('*' also matches '/')")
    t = p.add_argument_group("tests")
    t.add_argument("--python", default=env("MARK_SKEPTIC_PYTHON", DEFAULT_PYTHON),
                   help="interpreter for default test and gate commands (default: python3)")
    t.add_argument("--test-cmd", help="targeted test command for red-first and mutants "
                   "(default: '<python> -m pytest -q -p no:cacheprovider <test files changed by the patch>' "
                   "for pytest; 'node --test --test-reporter=tap <changed node tests>' for node; "
                   "Gradle/Maven targeted test command for java)")
    t.add_argument("--runner", choices=RUNNERS, default="auto",
                   help="test runner for red-first, mutants and the default gate (default: auto). "
                   "auto: when --test-cmd is given, classifies --test-cmd first (pytest, node, java, godot, unity, "
                   "junit when --junit-dir is also given, else generic); without --test-cmd, falls back "
                   "to changed test files (Python, Node, Java, Godot, Unity) and project markers. "
                   "Explicit --runner always wins in mixed-language repositories.")
    t.add_argument("--test-globs", nargs="+", action="extend", default=[], metavar="GLOB",
                   help="fnmatch globs identifying test files (overrides heuristic test-path classification "
                   "for red-first and mutation testing)")
    t.add_argument("--build-cmd",
                   help="optional build command run before targeted tests and gate "
                   "(build failure or timeout fails closed as incomplete)")
    t.add_argument("--build-timeout", type=float, default=None, metavar="S",
                   help="timeout in seconds for --build-cmd (default: --test-timeout)")
    t.add_argument("--junit-dir", default=None, metavar="DIR",
                   help="directory containing JUnit XML reports (for --runner junit or extra reports for "
                   "--runner java/godot/unity; env fallback: MARK_SKEPTIC_JUNIT_DIR)")
    t.add_argument("--nunit-xml", default=None, metavar="PATH",
                   help="NUnit3 XML test results path (for --runner unity; env fallback: MARK_SKEPTIC_NUNIT_XML)")
    t.add_argument("--engine-dir", default=None, metavar="DIR",
                   help="Unreal Engine root directory (mounted read-only at /opt/ue for --runner unreal)")
    t.add_argument("--test-timeout", type=float, default=red_first.TEST_TIMEOUT, metavar="S")
    t.add_argument("--gate-cmd", help="full-suite gate command run with bash in the scratch tree "
                   "(default: '<python> -m pytest -q -p no:cacheprovider' for pytest, "
                   "'node --test' for node, or project test wrapper for java/godot/unity)")
    t.add_argument("--no-gate", action="store_true", help="skip the full-suite gate (noted in the report)")
    t.add_argument("--baseline-count", type=int, metavar="N",
                   help="minimum passed test count the gate must report (pytest summary, JUnit/NUnit XML, "
                   "Godot, TAP, or node); fewer counts as dropped tests")
    t.add_argument("--gate-timeout", type=float, default=gate.GATE_TIMEOUT, metavar="S")
    t.add_argument("--test-only", action="store_true",
                   help="verify a test-only patch (zero production files changed): enforces test-only "
                        "scope, runs base-vs-head behavioral verification and full-suite gate, and "
                        "skips LLM mutation testing")
    m = p.add_argument_group("mutation testing")
    m.add_argument("--llm-url", default=env("MARK_SKEPTIC_LLM_URL"),
                   help="Ollama base URL (http://host:11434) or OpenAI-compatible base (http://host:8080/v1)")
    m.add_argument("--llm-model", default=env("MARK_SKEPTIC_LLM_MODEL"), help="model name")
    m.add_argument("--llm-api", choices=llm.APIS, default=env("MARK_SKEPTIC_LLM_API", "auto"),
                   help="auto: '/v1' in the URL path means OpenAI-compatible, otherwise Ollama")
    m.add_argument("--llm-timeout", type=float, default=llm.LLM_TIMEOUT, metavar="S")
    raw_num_ctx = (env(llm.NUM_CTX_ENV) or "").strip()
    m.add_argument("--llm-num-ctx", type=int, default=raw_num_ctx or None, metavar="N",
                   help=f"Ollama context window size (options.num_ctx; env fallback: {llm.NUM_CTX_ENV})")
    m.add_argument("--max-mutants", type=int, default=mutants.MAX_MUTANTS, metavar="N")
    m.add_argument("--mutant-workers", type=_mutant_workers, default=None, metavar="N",
                   help=f"parallel mutant workers, 1..{mutants.MAX_WORKERS_LIMIT} "
                        f"(default: 1 for unity/unreal, {mutants.MAX_WORKERS} otherwise)")
    m.add_argument("--no-llm", action="store_true", help="skip LLM mutation testing")
    m.add_argument("--allow-deterministic-only", action="store_true",
                   help="accept REAL without LLM mutation evidence (pure CI mode)")
    o = p.add_argument_group("output and preflight")
    o.add_argument("--out", help="report file path (default: <out-dir>/mark-verdict-<head8>.md)")
    o.add_argument("--out-dir", default=".mark-skeptic", help="report directory (default: .mark-skeptic)")
    o.add_argument("--tmp-root", help="scratch parent directory (default: system temp dir)")
    o.add_argument("--max-tmp-used", type=float, default=preflight.MAX_TMP_USED, metavar="FRACTION",
                   help="fail fast (exit 3) when the scratch filesystem is at least this full (default: 0.80)")
    o.add_argument("--preflight-wait", type=float, default=preflight.DEFAULT_WAIT_S, metavar="S",
                   help="max seconds to wait for competing test runs to finish (default: 180)")
    o.add_argument("--preflight-poll", type=float, default=preflight.DEFAULT_POLL_S, metavar="S")
    o.add_argument("--no-competing-check", action="store_true",
                   help="do not look for competing pytest/tox/nox processes")
    o.add_argument("--keep-scratch", action="store_true", help="keep the scratch clone for debugging")
    o.add_argument("--token-log", metavar="PATH", default=None,
                   help="append one JSON line of token-usage and latency totals for this run to PATH "
                        "(default: MARK_SKEPTIC_TOKEN_LOG)")
    return p


def _is_pytest_cmd(test_cmd: str | None) -> bool:
    from mark_skeptic.evidence import split_pytest_cmd
    if not test_cmd:
        return False
    try:
        return split_pytest_cmd(test_cmd) is not None
    except ValueError:
        return False


def _starts_with_node(test_cmd: str | None) -> bool:
    if not test_cmd:
        return False
    try:
        args = shlex.split(test_cmd)
    except ValueError:
        return False
    return bool(args) and Path(args[0]).name in ("node", "nodejs")


def _is_java_cmd(test_cmd: str | None) -> bool:
    if not test_cmd:
        return False
    try:
        args = shlex.split(test_cmd)
    except ValueError:
        return False
    return bool(args) and Path(args[0]).name.lower() in JAVA_CMD_NAMES


def _has_java_build_markers(work: Path) -> bool:
    return any((work / marker).is_file() for marker in (*JAVA_GRADLE_MARKERS, *JAVA_MAVEN_MARKERS))


def _first_wrapped_arg(args: list[str]) -> str | None:
    exe = Path(args[0]).name.lower()
    if exe not in _SHELL_WRAPPERS:
        return None
    for arg in args[1:]:
        if arg.startswith("-"):
            continue
        if exe == "env" and "=" in arg:
            continue
        return arg
    return None


def _is_godot_cmd(test_cmd: str | None) -> bool:
    if not test_cmd:
        return False
    try:
        args = shlex.split(test_cmd)
    except ValueError:
        return False
    if not args:
        return False
    if Path(args[0]).name.lower() in GODOT_CMD_NAMES:
        return True
    wrapped = _first_wrapped_arg(args)
    if wrapped and Path(wrapped).name.lower() in GODOT_CMD_NAMES:
        return True
    for arg in args:
        norm = scope.normalize(arg).lower()
        if norm.endswith(("addons/gdunit4/runtest.sh", "gut_cmdln.gd")):
            return True
    return False


def _is_unity_script_name(name: str) -> bool:
    low = name.lower()
    return low in UNITY_CMD_NAMES or (low.endswith(".sh") and "unity" in low and "test" in low)


def _is_unity_cmd(test_cmd: str | None) -> bool:
    if not test_cmd:
        return False
    try:
        args = shlex.split(test_cmd)
    except ValueError:
        return False
    if not args:
        return False
    if _is_unity_script_name(Path(args[0]).name):
        return True
    wrapped = _first_wrapped_arg(args)
    if wrapped and _is_unity_script_name(Path(wrapped).name):
        return True
    for arg in args:
        low = arg.lower()
        if low in ("-runtests", "-testresults", "--test-results") or low.startswith(
            ("-testresults=", "--test-results=")
        ):
            return True
    return False


def _is_ctest_cmd(test_cmd: str | None) -> bool:
    if not test_cmd:
        return False
    try:
        args = shlex.split(test_cmd)
    except ValueError:
        return False
    if not args:
        return False
    if Path(args[0]).name.lower() in CTEST_CMD_NAMES:
        return True
    wrapped = _first_wrapped_arg(args)
    return bool(wrapped and Path(wrapped).name.lower() in CTEST_CMD_NAMES)


def _has_godot_markers(work: Path) -> bool:
    return (work / "project.godot").is_file()


def _has_unity_project_version(work: Path) -> bool:
    return (work / "ProjectSettings" / "ProjectVersion.txt").is_file()


def _has_unity_markers(work: Path) -> bool:
    return _has_unity_project_version(work) and (work / "Assets").is_dir()


def select_runner(requested: str, changed, test_cmd: str | None, work: Path | None = None, *,
                  junit_dir: str | None = None, nunit_xml: str | None = None,
                  engine_dir: str | None = None) -> str:
    """Resolve --runner auto: classify explicit --test-cmd first, else changed files and build markers."""
    if requested != "auto":
        return requested
    if engine_dir and str(engine_dir).strip():
        return "unreal"
    if test_cmd and test_cmd.strip():
        if _is_pytest_cmd(test_cmd):
            return "pytest"
        if _starts_with_node(test_cmd):
            return "node"
        if _is_java_cmd(test_cmd):
            return "java"
        if _is_godot_cmd(test_cmd):
            return "godot"
        if _is_unity_cmd(test_cmd):
            return "unity"
        if _is_ctest_cmd(test_cmd):
            return "ctest"
        if nunit_xml and str(nunit_xml).strip():
            return "unity"
        if junit_dir and str(junit_dir).strip():
            return "junit"
        return "generic"
    if any(scope.is_test_path(p) and p.endswith(".py") for p in changed):
        return "pytest"
    if any(p.endswith(NODE_TEST_SUFFIXES) and scope.is_language_test_path(p) for p in changed):
        return "node"
    if any(scope.is_java_test_path(p) for p in changed):
        return "java"
    if any(scope.is_godot_test_path(p) for p in changed):
        return "godot"
    if work is not None and _has_unity_project_version(work) and any(scope.is_unity_test_path(p) for p in changed):
        return "unity"
    if work is not None and _has_godot_markers(work):
        return "godot"
    if work is not None and _has_unity_markers(work):
        return "unity"
    if work is not None and _has_java_build_markers(work):
        return "java"
    return "pytest"


_TYPED_RUNNER_TEST_SUFFIXES: dict[str, tuple[str, ...]] = {
    "pytest": (".py",),
    "node": (".js", ".mjs", ".cjs", ".ts", ".mts", ".cts"),
    "unity": (".cs", ".cs.meta"),
    "godot": (".gd", ".gd.uid"),
    "java": (".java", ".kt", ".kts", ".groovy"),
}


def runner_test_mismatch(runner: str, changed, *, test_globs: tuple[str, ...] = ()) -> str:
    """Return a finding when a typed runner cannot execute any changed test file."""
    suffixes = _TYPED_RUNNER_TEST_SUFFIXES.get(runner)
    if not suffixes:
        return ""
    changed_tests = [
        p for p in changed
        if scope.is_test_file(p, multilang=True, test_globs=test_globs)
    ]
    if not changed_tests:
        return ""
    if any(p.lower().endswith(suffixes) for p in changed_tests):
        return ""
    return f"runner '{runner}' cannot execute any changed test file(s): {', '.join(changed_tests)}"


def _java_test_class(path: str) -> str:
    parts = PurePosixPath(path).parts
    for i in range(len(parts) - 2):
        if parts[i] == "src" and parts[i + 1] in ("test", "it") and parts[i + 2] == "java":
            rel = parts[i + 3:]
            if rel:
                return ".".join((*rel[:-1], PurePosixPath(rel[-1]).stem))
    return PurePosixPath(path).stem


def default_java_cmd(work: Path, changed, *, test_globs: tuple[str, ...] = ()) -> str:
    tests = [_java_test_class(p) for p in changed
             if (p.endswith(".java") and scope.is_test_file(p, multilang=True, test_globs=test_globs)
                 if test_globs else scope.is_java_test_path(p))
             and (work / p).is_file()]
    if any((work / m).is_file() for m in JAVA_GRADLE_MARKERS):
        tool = "./gradlew" if (work / "gradlew").is_file() else "gradle"
        if tests:
            return " ".join([tool, "test", "--rerun-tasks",
                             *(f"--tests {shlex.quote(cls)}" for cls in tests)])
        return f"{tool} test --rerun-tasks"
    if any((work / m).is_file() for m in JAVA_MAVEN_MARKERS):
        tool = "./mvnw" if (work / "mvnw").is_file() else "mvn"
        if tests:
            return f"{tool} test -Dtest={shlex.quote(','.join(tests))}"
        return f"{tool} test"
    return ""


def default_java_gate_cmd(work: Path) -> str:
    if any((work / m).is_file() for m in JAVA_GRADLE_MARKERS):
        tool = "./gradlew" if (work / "gradlew").is_file() else "gradle"
        return f"{tool} test --rerun-tasks"
    if any((work / m).is_file() for m in JAVA_MAVEN_MARKERS):
        tool = "./mvnw" if (work / "mvnw").is_file() else "mvn"
        return f"{tool} test"
    return ""


def _godot_bin() -> str:
    if shutil.which("godot"):
        return "godot"
    if shutil.which("godot4"):
        return "godot4"
    return "godot"


def default_godot_cmd(work: Path, changed, *, test_globs: tuple[str, ...] = ()) -> str:
    tests = [
        p for p in changed
        if (p.endswith(".gd") and scope.is_test_file(p, multilang=True, test_globs=test_globs)
            if test_globs else scope.is_godot_test_path(p))
        and (work / p).is_file()
    ]
    for rel in GODOT_WRAPPERS:
        if (work / rel).is_file():
            if tests:
                return " ".join(["bash", rel, *map(shlex.quote, tests)])
            return f"bash {rel}"
    if (work / "addons" / "gdUnit4" / "runtest.sh").is_file():
        if tests:
            return " ".join(["bash", "addons/gdUnit4/runtest.sh", *(f"-a {shlex.quote(t)}" for t in tests)])
        target = "tests" if (work / "tests").is_dir() else ("test" if (work / "test").is_dir() else ".")
        return f"bash addons/gdUnit4/runtest.sh -a {target}"
    if (work / "addons" / "gut" / "gut_cmdln.gd").is_file():
        exe = _godot_bin()
        if tests:
            return " ".join([
                exe, "--headless", "-s", "addons/gut/gut_cmdln.gd",
                *(f"-gtest={shlex.quote('res://' + scope.normalize(t))}" for t in tests),
                "-gexit",
            ])
        return f"{exe} --headless -s addons/gut/gut_cmdln.gd -gexit"
    return ""


def default_godot_gate_cmd(work: Path) -> str:
    for rel in GODOT_WRAPPERS:
        if (work / rel).is_file():
            return f"bash {rel}"
    if (work / "addons" / "gdUnit4" / "runtest.sh").is_file():
        target = "tests" if (work / "tests").is_dir() else ("test" if (work / "test").is_dir() else ".")
        return f"bash addons/gdUnit4/runtest.sh -a {target}"
    if (work / "addons" / "gut" / "gut_cmdln.gd").is_file():
        return f"{_godot_bin()} --headless -s addons/gut/gut_cmdln.gd -gexit"
    return ""


def default_unity_cmd(work: Path, changed=(), *, test_globs: tuple[str, ...] = ()) -> str:
    del changed, test_globs
    for rel in UNITY_WRAPPERS:
        if (work / rel).is_file():
            return f"bash {rel}"
    return ""


def default_unity_gate_cmd(work: Path) -> str:
    for rel in UNITY_WRAPPERS:
        if (work / rel).is_file():
            return f"bash {rel}"
    return ""


def default_node_cmd(work: Path, changed, *, test_globs: tuple[str, ...] = ()) -> str:
    tests = [p for p in changed if p.endswith(NODE_TEST_SUFFIXES)
             and scope.is_test_file(p, multilang=True, test_globs=test_globs)
             and (work / p).is_file()]
    if not tests:
        return ""
    return " ".join(["node", "--test", "--test-reporter=tap", *map(shlex.quote, tests)])


def default_test_cmd(work: Path, changed, python: str, *, test_globs: tuple[str, ...] = ()) -> str:
    tests = [p for p in changed if scope.is_test_file(p, multilang=False, test_globs=test_globs)
             and p.endswith(".py") and Path(p).name != "conftest.py" and (work / p).is_file()]
    if not tests:
        return ""
    return " ".join([shlex.quote(python), "-m", "pytest", "-q", "-p", "no:cacheprovider",
                     *map(shlex.quote, tests)])


def pipeline(args, root: Path) -> Evidence:
    head = None if args.patch else (args.head or "HEAD")
    work, ident = sandbox.prepare(args.repo, args.base, root, head=head, patch=args.patch,
                                  deps_repo=args.deps_repo)
    allow = args.allow_deterministic_only
    test_only = bool(getattr(args, "test_only", False))
    want_llm = not args.no_llm and bool(args.llm_url)
    llm_status = LlmStatus(want_llm, args.llm_api, args.llm_model or "")
    if not ident.ok:
        return Evidence(ident, llm=llm_status, allow_deterministic_only=allow, test_only=test_only)
    sc = scope.check(ident.changed, args.allowed_files, args.allowed_globs)
    if sc.stray:
        return Evidence(ident, sc, llm=llm_status, allow_deterministic_only=allow, test_only=test_only)
    test_globs = tuple(args.test_globs)
    if test_only:
        non_test = tuple(sorted(
            p for p in ident.changed
            if not scope.is_test_file(p, multilang=True, test_globs=test_globs)
        ))
        if non_test:
            return Evidence(
                ident, sc,
                llm=LlmStatus(want_llm, args.llm_api, args.llm_model or "",
                              skipped="test-only scope violation"),
                allow_deterministic_only=allow,
                test_only=True,
                non_test_files=non_test,
            )
    hygiene = source_hygiene.check(work, ident.changed, test_globs=test_globs)
    build_timeout = args.build_timeout if args.build_timeout is not None else args.test_timeout
    runner = select_runner(args.runner, ident.changed, args.test_cmd, work=work,
                           junit_dir=args.junit_dir, nunit_xml=args.nunit_xml,
                           engine_dir=args.engine_dir)
    if runner == "unreal":
        from mark_skeptic import unreal_observer
        unreal_observer.validate_engine_dir(args.engine_dir)
        unreal_observer.require_bwrap()
    if runner == "node":
        test_cmd = args.test_cmd or default_node_cmd(work, ident.changed, test_globs=test_globs)
    elif runner == "java":
        test_cmd = args.test_cmd or default_java_cmd(work, ident.changed, test_globs=test_globs)
    elif runner == "godot":
        test_cmd = args.test_cmd or default_godot_cmd(work, ident.changed, test_globs=test_globs)
    elif runner == "unity":
        test_cmd = args.test_cmd or default_unity_cmd(work, ident.changed, test_globs=test_globs)
    elif runner in ("generic", "junit", "tap", "ctest", "unreal"):
        test_cmd = args.test_cmd or ""
    else:
        test_cmd = args.test_cmd or default_test_cmd(work, ident.changed, args.python, test_globs=test_globs)

    if test_cmd:
        mismatch = runner_test_mismatch(runner, ident.changed, test_globs=test_globs)
        if mismatch:
            return Evidence(
                ident, sc,
                llm=LlmStatus(want_llm, args.llm_api, args.llm_model or "",
                              skipped="runner/test mismatch"),
                allow_deterministic_only=allow,
                test_only=test_only,
                runner_mismatch=mismatch,
            )
        if test_only:
            red = red_first.check_test_only(work, ident.base, ident.changed, test_cmd, args.test_timeout,
                                            runner=runner, test_globs=test_globs, build_cmd=args.build_cmd,
                                            build_timeout=build_timeout, junit_dir=args.junit_dir,
                                            nunit_xml=args.nunit_xml, engine_dir=args.engine_dir)
        else:
            red = red_first.check(work, ident.base, ident.changed, test_cmd, args.test_timeout,
                                  runner=runner, test_globs=test_globs, build_cmd=args.build_cmd,
                                  build_timeout=build_timeout, junit_dir=args.junit_dir,
                                  nunit_xml=args.nunit_xml, engine_dir=args.engine_dir)
        red_first.restore(work)
    elif runner in ("generic", "junit", "tap", "ctest", "unreal"):
        red = RedFirstResult(False, False, False, f"{runner} runner needs --test-cmd")
    elif runner == "java":
        red = RedFirstResult(False, False, False, "no Gradle/Maven build file in the repo and no --test-cmd")
    elif runner == "godot":
        red = RedFirstResult(False, False, False, "no Godot test runner found in the repo and no --test-cmd")
    elif runner == "unity":
        red = RedFirstResult(False, False, False, "unity runner needs --test-cmd or a unity test wrapper")
    else:
        red = RedFirstResult(False, False, False, "no test files in the patch and no --test-cmd")

    # Inapplicable checks (e.g. test-only patches) still need full-suite evidence.
    red_first_ok = red.red and red.green
    if args.no_gate:
        gate_res = GateResult(False, detail="--no-gate")
    elif runner in ("generic", "junit", "tap", "ctest", "unreal") and not args.gate_cmd and not test_cmd:
        gate_res = GateResult(True, False, 0, None, f"{runner} runner needs --test-cmd")
    else:
        if args.gate_cmd:
            cmd = args.gate_cmd
        elif runner == "node":
            cmd = "node --test"
        elif runner == "java":
            cmd = default_java_gate_cmd(work) or test_cmd
        elif runner == "godot":
            cmd = default_godot_gate_cmd(work) or test_cmd
        elif runner == "unity":
            cmd = default_unity_gate_cmd(work) or test_cmd
        elif runner in ("generic", "junit", "tap", "ctest", "unreal"):
            cmd = test_cmd
        else:
            cmd = f"{shlex.quote(args.python)} -m pytest -q -p no:cacheprovider"
        if runner == "java" and not cmd:
            gate_res = GateResult(True, False, 0, None, "java runner needs --gate-cmd or a Gradle/Maven build file")
        elif runner == "godot" and not cmd:
            gate_res = GateResult(True, False, 0, None, "godot runner needs --gate-cmd or a Godot test wrapper")
        elif runner == "unity" and not cmd:
            gate_res = GateResult(True, False, 0, None, "unity runner needs --test-cmd or a unity test wrapper")
        elif red.applicable and not red_first_ok:
            gate_res = GateResult(False, detail="red-first failed")
        else:
            gate_res = gate.run_gate(work, cmd, timeout=args.gate_timeout,
                                     baseline_count=args.baseline_count, runner=runner,
                                     build_cmd=args.build_cmd, build_timeout=build_timeout,
                                     junit_dir=args.junit_dir, nunit_xml=args.nunit_xml,
                                     engine_dir=args.engine_dir)
            red_first.restore(work)

    found = ()
    gate_ok = args.no_gate or gate_res.passed
    candidate_ok = gate_ok and red.applicable and red_first_ok
    if test_only:
        llm_status = LlmStatus(want_llm, args.llm_api, args.llm_model or "", skipped="test-only mode")
    elif want_llm and not candidate_ok:
        llm_status = LlmStatus(True, args.llm_api, args.llm_model or "", skipped="candidate checks failed")
    elif want_llm:
        # Only surviving changed production files: test edits must not change the prompt and deleted files are never mutated.
        if mutants.is_delete_only_production(work, ident.changed, runner, test_globs=test_globs):
            llm_status = LlmStatus(True, args.llm_api, args.llm_model or "", skipped="delete-only production diff")
        else:
            diff = mutants.production_diff(work, ident.base, ident.changed, runner, test_globs=test_globs)
            try:
                if diff is None:
                    raise llm.LlmError("cannot diff the candidate", "llm_config")
                if not test_cmd:
                    raise llm.LlmError("no targeted tests to run mutants against", "llm_config")

                def _propose_and_run(feedback: str = ""):
                    specs = llm.propose_mutants(diff, args.llm_url, args.llm_model or "", api=args.llm_api,
                                                timeout=args.llm_timeout, max_mutants=args.max_mutants,
                                                runner=runner, test_globs=test_globs,
                                                num_ctx=getattr(args, "llm_num_ctx", None),
                                                retry_feedback=feedback)
                    return mutants.run_mutants(specs, ident.changed, work, root / "mutants", test_cmd, ident.base,
                                               max_mutants=args.max_mutants, timeout=args.test_timeout,
                                               runner=runner, test_globs=test_globs, build_cmd=args.build_cmd,
                                               build_timeout=build_timeout, junit_dir=args.junit_dir,
                                               nunit_xml=args.nunit_xml, engine_dir=args.engine_dir,
                                               mutant_workers=args.mutant_workers)

                found = _propose_and_run()
                if found and not any(m.status in RAN for m in found):
                    retry_reasons = [
                        f"- {m.spec.path}: {m.detail}"
                        for m in found
                        if m.status == "invalid" and (
                            "'old' text occurs multiple times" in m.detail
                            or "'old' text occurs 0 times" in m.detail
                        )
                    ]
                    if retry_reasons:
                        feedback = (
                            "Your previous mutant snippets could not be applied uniquely:\n"
                            + "\n".join(retry_reasons[:8])
                            + "\nInclude enough adjacent unchanged surrounding lines (such as a section header) "
                            "in 'old' and repeat them verbatim in 'new' so 'old' matches exactly once."
                        )
                        found = _propose_and_run(feedback)
            except llm.LlmError as exc:
                llm_status = LlmStatus(True, args.llm_api, args.llm_model or "", exc.code, detail=exc.detail)
    return Evidence(ident, sc, gate_res, red, found, llm_status, allow, hygiene=hygiene, test_only=test_only)


def _positive_int(value: str) -> int:
    try:
        n = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid integer value: {value!r}") from exc
    if n < 1:
        raise argparse.ArgumentTypeError("must be 1 or greater")
    return n


def build_stats_parser() -> argparse.ArgumentParser:
    p = _Parser(prog="mark-skeptic stats",
                description="Summarize the token-usage ledger written by --token-log. Read only.")
    p.add_argument("--token-log", metavar="PATH", default=None,
                   help="ledger to read (default: MARK_SKEPTIC_TOKEN_LOG)")
    p.add_argument("--json", action="store_true", help="print the summary as JSON")
    p.add_argument("--last", type=_positive_int, metavar="N", default=None,
                   help="only consider the last N ledger lines")
    return p


def stats_main(argv) -> int:
    try:
        args = build_stats_parser().parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 3
    path = token_usage.resolve_log_path(args.token_log)
    if not path:
        print("mark-skeptic stats: no token log given (--token-log or MARK_SKEPTIC_TOKEN_LOG)", file=sys.stderr)
        return 3
    try:
        records, malformed = token_usage.read_records(Path(path).expanduser(), args.last)
    except token_usage.TokenLogError as exc:
        print(f"mark-skeptic stats: cannot read token log: {exc}", file=sys.stderr)
        return 3
    groups = token_usage.summarize(records)
    if args.json:
        print(json.dumps({"records": len(records), "malformed_lines": malformed, "groups": groups}, indent=2))
    else:
        sys.stdout.write(token_usage.render_stats(groups, malformed, len(records)))
    return 0


def _usage_api(args) -> str:
    if not args.llm_url or args.no_llm:
        return ""
    try:
        return llm.detect_api(args.llm_url, args.llm_api or "auto")
    except llm.LlmError:
        return args.llm_api or ""


def _write_token_log(args, ev: Evidence, label: str) -> None:
    path = token_usage.resolve_log_path(getattr(args, "token_log", None))
    if not path:
        return
    usage = ev.usage or token_usage.RunUsage()
    record = {
        "ts_utc": token_usage.utc_now(),
        "repo": str(getattr(args, "repo", ".")),
        "head_sha": ev.identity.head,
        "base_ref": str(getattr(args, "base", "")),
        "model": usage.model,
        "api": usage.api,
        "verdict": label,
        "mutants_proposed": len(ev.mutants),
        "mutants_killed": sum(1 for m in ev.mutants if m.status == "killed"),
        "calls": usage.calls,
        "prompt_tokens": usage.prompt_tokens,
        "completion_tokens": usage.completion_tokens,
        "total_tokens": usage.total_tokens,
        "elapsed_ms": usage.elapsed_ms,
    }
    try:
        token_usage.append_record(str(Path(path).expanduser()), record)
    except token_usage.TokenLogError as exc:
        print(f"mark-skeptic: token log not written: {exc}", file=sys.stderr)
    except (OSError, ValueError) as exc:
        print(f"mark-skeptic: token log not written: {type(exc).__name__}", file=sys.stderr)


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] == ["stats"]:
        return stats_main(argv[1:])
    args = build_parser().parse_args(argv)
    if args.llm_url and not args.no_llm and not args.llm_model:
        print("mark-skeptic: --llm-model is required with --llm-url", file=sys.stderr)
        return 3
    tmp_root = args.tmp_root
    probe_path = tmp_root or os.environ.get("TMPDIR") or "/tmp"
    if tmp_root:
        Path(tmp_root).mkdir(parents=True, exist_ok=True)
    calls: list = []
    blocked = preflight.check(None, () if args.no_competing_check else None, path=probe_path,
                              max_used=args.max_tmp_used, wait_s=args.preflight_wait,
                              poll_s=args.preflight_poll)
    if blocked:
        ev = Evidence(IdentityResult(False, infra=True), error=f"preflight: {blocked}")
    else:
        root = sandbox.make_root(tmp_root)
        prev_sigterm = None
        in_main = threading.current_thread() is threading.main_thread()
        if in_main:
            def _handle_sigterm(_signum, _frame):
                raise SystemExit(128 + signal.SIGTERM)
            prev_sigterm = signal.signal(signal.SIGTERM, _handle_sigterm)
        try:
            with token_usage.capture() as calls:
                ev = pipeline(args, root)
        except (OSError, ValueError, RuntimeError) as exc:
            ev = Evidence(IdentityResult(False, infra=True), error=f"infrastructure: {type(exc).__name__}")
        finally:
            if in_main and prev_sigterm is not None:
                signal.signal(signal.SIGTERM, prev_sigterm)
            if args.keep_scratch:
                print(f"scratch kept: {root}", file=sys.stderr)
            else:
                sandbox.remove_root(root)
    usage = token_usage.aggregate(calls, api=_usage_api(args), model=args.llm_model or "")
    ev = dataclasses.replace(ev, usage=usage)
    label, reasons, notes = decide(ev)
    report = Report(label, reasons, ev, notes)
    out = Path(args.out) if args.out else Path(args.out_dir) / report_name(report)
    try:
        receipt = write_report(report, out.expanduser())
    except OSError as exc:
        receipt = None
        print(f"mark-skeptic: could not write report: {type(exc).__name__}", file=sys.stderr)
        label = "ERROR" if label == "REAL" else label
    _write_token_log(args, ev, label)
    print(f"{DISPLAY_NAME} VERDICT: {label}")
    if receipt is not None:
        path, digest = receipt
        print(f"report: {path}\nsha256: {digest}")
    for r in reasons:
        print(f"  - {r}")
    for n in notes:
        print(f"  note: {n}")
    return EXIT_CODES[label]
