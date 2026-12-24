"""Universal language support: scope classification, --test-globs, lockfiles, CRLF mutants,
build gating, signal classification, JUnit/TAP/Node observers, git clean -fdxq, and workers.
"""
from __future__ import annotations

import importlib
import importlib.util
import inspect
import os
import shutil
import sys
from pathlib import Path

import pytest

from mark_skeptic import (
    cli,
    gate,
    generic_observer,
    mutants,
    red_first,
    scope,
)
from mark_skeptic.models import MutantSpec

SCOPE = ("--allowed-globs", "*")
HAS_MAKE = shutil.which("make") is not None
HAS_CC = shutil.which("cc") is not None
HAS_NODE = shutil.which("node") is not None


def llm_args(fake_llm):
    return ("--llm-url", fake_llm.url, "--llm-model", "fake")


# ---------- Universal test-path classification & --test-globs ----------

@pytest.mark.parametrize("path,expected", [
    # Rust
    ("tests/integration.rs", True),
    ("src/math_test.rs", True),
    ("src/lib.rs", False),
    ("src/contest.rs", False),
    # C / C++
    ("tests/test_add.c", True),
    ("unittests/math.cpp", True),
    ("unit_tests/math.cc", True),
    ("src/add_test.c", True),
    ("src/add_tests.cpp", True),
    ("src/AddTest.cpp", True),
    ("src/AddTests.cc", True),
    ("src/TestAdd.cpp", True),
    ("src/Test_Add.c", True),
    ("src/latest.c", False),
    ("src/add.c", False),
    ("src/Testing.cpp", False),
    ("src/Test.cpp", False),
    ("src/INIT.c", False),
    # C# / .NET
    ("MyApp.Tests/Calculator.cs", True),
    ("MyApp.Test/Calculator.cs", True),
    ("MyApp.UnitTests/Calculator.cs", True),
    ("MyApp.IntegrationTests/Api.cs", True),
    ("Tests/Calc.cs", True),
    ("src/CalcTests.cs", True),
    ("src/Calc.Tests.cs", True),
    ("src/Calculator.cs", False),
    # Go
    ("pkg/calc_test.go", True),
    ("pkg/testdata/sample.json", True),
    ("pkg/calc.go", False),
    # Godot / GDScript
    ("test/unit/test_player.gd", True),
    ("tests/player_test.gd", True),
    ("scripts/test_enemy.gd", True),
    ("scripts/player.gd", False),
    # Assembly
    ("tests/test_add.S", True),
    ("src/add_test.asm", True),
    ("src/add.S", False),
    ("src/add.asm", False),
    ("src/EXIT.S", False),
    # JS / TS / Ruby / Scala / Kotlin / Cypress
    ("src/app.test.ts", True),
    ("src/app.spec.tsx", True),
    ("src/App.Spec.ts", True),
    ("cypress/e2e/login.cy.ts", True),
    ("spec/models/user_spec.rb", True),
    ("specs/api_specs.rb", True),
    ("src/ParserSpec.scala", True),
    ("src/ApiSpecs.kt", True),
    ("src/OrderIT.kt", True),
    ("src/IT.json", False),
])
def test_universal_language_test_path_classification(path, expected):
    assert scope.is_language_test_path(path) is expected


def test_is_test_path_unchanged_for_pure_pytest():
    assert scope.is_test_path("tests/test_calc.py") is True
    assert scope.is_test_path("calc_test.py") is True
    assert scope.is_test_path("conftest.py") is True
    assert scope.is_test_path("MyApp.Tests/Calc.cs") is False
    assert scope.is_test_path("src/AddTest.cpp") is False
    assert scope.is_test_path("pkg/calc_test.go") is False


def test_test_globs_override_heuristics():
    assert "test_globs" in inspect.signature(scope.is_language_test_path).parameters
    assert hasattr(scope, "is_test_file")
    globs = ("harness/*", "checks/*.py")
    assert scope.is_language_test_path("harness/verify.sh", test_globs=globs) is True
    assert scope.is_language_test_path("checks/run.py", test_globs=globs) is True
    # Heuristic test path is overridden to production when not in test_globs
    assert scope.is_language_test_path("tests/test_calc.py", test_globs=globs) is False
    assert scope.is_test_file("harness/verify.sh", multilang=False, test_globs=globs) is True
    assert scope.is_test_file("tests/test_calc.py", multilang=False, test_globs=globs) is False


def test_test_globs_end_to_end_cli(make_repo, run_cli, fake_llm):
    base = {
        "src/core.sh": "add() {\n  echo $(( $1 - $2 ))\n}\n",
        "harness/verify.sh": '. ./src/core.sh\n[ "$(add 2 3)" = "5" ] || exit 1\n',
    }
    head = {
        "src/core.sh": "add() {\n  echo $(( $1 + $2 ))\n}\n",
        "harness/verify.sh": '. ./src/core.sh\n[ "$(add 2 3)" = "5" ] || exit 1\n[ "$(add -1 4)" = "3" ] || exit 1\n',
    }
    repo, base_sha, head_sha = make_repo(base, head)
    fake_llm.mutants = [{"path": "src/core.sh", "old": "$1 + $2", "new": "$1 * $2"}]
    rc, out, report = run_cli(
        repo, base_sha, *llm_args(fake_llm), *SCOPE,
        "--test-globs", "harness/*",
        "--test-cmd", "sh harness/verify.sh",
        head=head_sha,
    )
    assert rc == 0, report
    assert "VERDICT: REAL" in out
    prompt = fake_llm.requests[0][1]["messages"][0]["content"]
    assert "src/core.sh" in prompt
    assert "harness/verify.sh" not in prompt


# ---------- Expanded lockfiles ----------

@pytest.mark.parametrize("name", [
    "packages.lock.json",
    "bun.lock",
    "bun.lockb",
    "flake.lock",
    "pubspec.lock",
    "mix.lock",
    "Podfile.lock",
    "sub/Cargo.lock",
])
def test_expanded_lockfiles_filtered_and_rejected_unconditionally(tmp_path, name):
    assert scope.is_lockfile(name) is True
    changed = ("src/app.py", name)
    assert mutants.production_files(changed, runner="pytest") == ("src/app.py",)
    assert mutants.production_files(changed, runner="generic") == ("src/app.py",)

    target = tmp_path / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("v=1\n")
    spec = MutantSpec("m1", name, "v=1", "v=2")
    assert mutants.validate(spec, frozenset({name}), tmp_path, lambda _: frozenset({1}), multilang=False) == (
        "lockfiles are not mutated"
    )
    assert mutants.validate(spec, frozenset({name}), tmp_path, lambda _: frozenset({1}), multilang=True) == (
        "lockfiles are not mutated"
    )


def test_lockfile_excluded_from_production_diff(make_repo):
    repo, base_sha, _head_sha = make_repo(
        {"calc.py": "def add(a, b):\n    return a - b\n", "flake.lock": '{"v": 1}\n'},
        {"calc.py": "def add(a, b):\n    return a + b\n", "flake.lock": '{"v": 2}\n'},
    )
    diff = mutants.production_diff(repo, base_sha, ("calc.py", "flake.lock"), runner="pytest")
    assert diff is not None
    assert "calc.py" in diff
    assert "flake.lock" not in diff


# ---------- select_runner() precedence ----------

@pytest.mark.parametrize("requested,changed,test_cmd,junit_dir,want", [
    ("auto", ("src/add.S", "tests/test_add.py"), "make test", None, "generic"),
    ("auto", ("src/add.S", "tests/test_add.py"), "make test", "reports", "junit"),
    ("auto", ("src/Calc.java", "src/test/java/CalcTest.java"), "pytest -q", None, "pytest"),
    ("auto", ("src/Calc.java", "src/test/java/CalcTest.java"), "node --test a.test.mjs", None, "node"),
    ("auto", ("calc.py", "tests/test_calc.py"), "./gradlew test", "reports", "java"),
    ("auto", ("calc.py", "tests/test_calc.py"), None, "reports", "pytest"),
    ("auto", ("foo.mjs", "tests/foo.test.mjs"), None, None, "node"),
    ("auto", ("src/main/java/A.java", "src/test/java/ATest.java"), None, None, "java"),
    ("junit", ("calc.py", "tests/test_calc.py"), "pytest -q", "reports", "junit"),
    ("tap", ("calc.py", "tests/test_calc.py"), "sh run.sh", None, "tap"),
])
def test_select_runner_precedence(requested, changed, test_cmd, junit_dir, want):
    if junit_dir is not None:
        assert "junit_dir" in inspect.signature(cli.select_runner).parameters
        assert cli.select_runner(requested, changed, test_cmd, junit_dir=junit_dir) == want
    else:
        assert cli.select_runner(requested, changed, test_cmd) == want


# ---------- Assembly + Python harness (make test) ----------

@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
def test_assembly_plus_python_harness_with_make_test(make_repo, run_cli, fake_llm):
    py = sys.executable
    makefile = (
        "test:\n"
        f"\t{py} tests/test_add.py\n"
    )
    asm_base = ".global add\nadd:\n  sub %esi, %edi\n  mov %edi, %eax\n  ret\n"
    asm_head = ".global add\nadd:\n  add %esi, %edi\n  mov %edi, %eax\n  ret\n"
    harness = (
        "import pathlib, sys\n"
        "src = pathlib.Path('src/add.S').read_text()\n"
        "if 'add %esi, %edi' not in src:\n"
        "    sys.exit(1)\n"
    )
    repo, base_sha, head_sha = make_repo(
        {"Makefile": makefile, "src/add.S": asm_base},
        {"src/add.S": asm_head, "tests/test_add.py": harness},
    )
    fake_llm.mutants = [{"path": "src/add.S", "old": "add %esi, %edi", "new": "xor %esi, %edi"}]
    rc, out, report = run_cli(
        repo, base_sha, *llm_args(fake_llm), *SCOPE,
        "--test-cmd", "make test",
        head=head_sha,
    )
    assert rc == 0, report
    assert "VERDICT: REAL" in out
    assert "Mutants: 1/1 killed" in report
    prompt = fake_llm.requests[0][1]["messages"][0]["content"]
    assert "src/add.S" in prompt and "tests/test_add.py" not in prompt


# ---------- --build-cmd fail-closed & post-build SIGABRT/SIGSEGV ----------

def test_generic_build_cmd_failure_skips_test_cmd_and_returns_incomplete(tmp_path):
    assert "build_cmd" in inspect.signature(generic_observer.observe).parameters
    sentinel = tmp_path / "test_ran.txt"
    r = generic_observer.observe(
        tmp_path,
        f"echo ran > {sentinel.name}; exit 1",
        timeout=30,
        build_cmd="exit 2",
    )
    assert r.outcome == "incomplete"
    assert not sentinel.exists()


def test_generic_build_cmd_timeout_returns_incomplete(tmp_path):
    assert "build_cmd" in inspect.signature(generic_observer.observe).parameters
    r = generic_observer.observe(
        tmp_path,
        "exit 0",
        timeout=30,
        build_cmd="sleep 5",
        build_timeout=0.2,
    )
    assert r.outcome == "incomplete"
    assert r.timed_out


@pytest.mark.parametrize("cmd,with_build,want", [
    ("exit 134", True, "assertion"),
    ("exit 134", False, "incomplete"),
    ("exit 132", True, "callfail"),
    ("exit 135", True, "callfail"),
    ("exit 136", True, "callfail"),
    ("exit 139", True, "callfail"),
    ("exit 139", False, "incomplete"),
    ("exit 124", True, "incomplete"),
    ("exit 126", True, "incomplete"),
    ("exit 127", True, "incomplete"),
    ("exit 137", True, "incomplete"),
    ("exit 143", True, "incomplete"),
    ("python3 -c 'import os, signal; os.kill(os.getpid(), signal.SIGABRT)'", True, "assertion"),
    ("python3 -c 'import os, signal; os.kill(os.getpid(), signal.SIGSEGV)'", True, "callfail"),
    ("python3 -c 'import os, signal; os.kill(os.getpid(), signal.SIGTERM)'", True, "incomplete"),
])
def test_generic_post_build_signal_classification(tmp_path, cmd, with_build, want):
    if with_build:
        assert "build_cmd" in inspect.signature(generic_observer.observe).parameters
        r = generic_observer.observe(tmp_path, cmd, timeout=30, build_cmd="true")
    else:
        r = generic_observer.observe(tmp_path, cmd, timeout=30)
    assert r.outcome == want


@pytest.mark.skipif(not HAS_CC, reason="C compiler (cc) is not installed")
def test_c_build_cmd_real_sigabrt_red_first_and_sigsegv_mutant_and_compile_fail_closed(make_repo, run_cli, fake_llm):
    c_base = "int add(int a, int b) {\n    return a - b;\n}\n"
    c_fixed = "int add(int a, int b) {\n    return a + b;\n}\n"
    c_test = (
        "#include <assert.h>\n"
        "int add(int a, int b);\n"
        "int main(void) {\n"
        "    assert(add(2, 3) == 5);\n"
        "    assert(add(-1, 4) == 3);\n"
        "    return 0;\n"
        "}\n"
    )
    repo, base_sha, head_sha = make_repo(
        {"add.c": c_base},
        {"add.c": c_fixed, "test_add.c": c_test},
    )
    build_cmd = "cc -o test_bin add.c test_add.c"

    # 1. Real fix: base fails via C assert() (SIGABRT), fixed passes, SIGSEGV mutant is killed -> REAL
    fake_llm.mutants = [
        {"path": "add.c", "old": "return a + b;", "new": "return *(volatile int *)0;"},
    ]
    rc, out, report = run_cli(
        repo, base_sha, *llm_args(fake_llm), *SCOPE,
        "--build-cmd", build_cmd, "--test-cmd", "./test_bin",
        head=head_sha,
    )
    assert rc == 0, report
    assert "VERDICT: REAL" in out
    assert "Mutants: 1/1 killed" in report

    # 2. Non-compiling mutant: build_cmd fails -> mutant error, NOT killed -> WEAK
    fake_llm.mutants = [
        {"path": "add.c", "old": "return a + b;", "new": "return a + ;"},
    ]
    rc2, out2, report2 = run_cli(
        repo, base_sha, *llm_args(fake_llm), *SCOPE,
        "--build-cmd", build_cmd, "--test-cmd", "./test_bin",
        head=head_sha,
    )
    assert rc2 == 1, report2
    assert "VERDICT: WEAK" in out2
    assert "error" in report2 and "no completed behavioral failure" in report2


@pytest.mark.skipif(not HAS_CC, reason="C compiler (cc) is not installed")
def test_c_build_cmd_compile_error_on_base_fails_closed_red_first(make_repo, run_cli):
    c_base = "int add(int a, int b) {\n    return a - ;\n}\n"
    c_fixed = "int add(int a, int b) {\n    return a + b;\n}\n"
    c_test = (
        "#include <assert.h>\n"
        "int add(int a, int b);\n"
        "int main(void) {\n"
        "    assert(add(2, 3) == 5);\n"
        "    return 0;\n"
        "}\n"
    )
    repo, base_sha, head_sha = make_repo(
        {"add.c": c_base},
        {"add.c": c_fixed, "test_add.c": c_test},
    )
    rc, out, report = run_cli(
        repo, base_sha, "--no-llm", "--allow-deterministic-only", *SCOPE,
        "--build-cmd", "cc -o test_bin add.c test_add.c",
        "--test-cmd", "./test_bin",
        head=head_sha,
    )
    assert rc == 1, report
    assert "VERDICT: WEAK" in out
    assert "lacks a verified behavioral failure" in report


def test_sigsegv_on_base_is_callfail_and_rejected_by_red_first(make_repo, run_cli):
    py = sys.executable
    base = {"impl.txt": "crash\n"}
    head = {"impl.txt": "ok\n", "tests/run.py": (
        "import os, pathlib, signal\n"
        "if pathlib.Path('impl.txt').read_text().strip() == 'crash':\n"
        "    os.kill(os.getpid(), signal.SIGSEGV)\n"
    )}
    repo, base_sha, head_sha = make_repo(base, head)
    rc, out, report = run_cli(
        repo, base_sha, "--no-llm", "--allow-deterministic-only", *SCOPE,
        "--build-cmd", "true",
        "--test-cmd", f"{py} tests/run.py",
        head=head_sha,
    )
    assert rc == 1, report
    assert "VERDICT: WEAK" in out
    assert "reverted outcome callfail" in report


# ---------- CRLF mutant preservation ----------

def test_crlf_mutant_preserves_exact_line_endings(make_repo, run_cli, fake_llm):
    py = sys.executable
    base_bytes = b"line1=1\r\nval=0\r\nline3=3\r\n"
    head_bytes = b"line1=1\r\nval=1\r\nline3=3\r\n"
    test_script = (
        "import pathlib, sys\n"
        "raw = pathlib.Path('config.ini').read_bytes()\n"
        "if b'\\r\\n' not in raw or b'\\n' != b'\\n':\n"
        "    sys.exit(2)\n"
        "if raw.replace(b'\\r\\n', b'').count(b'\\n') != 0:\n"
        "    sys.exit(2)\n"
        "if b'val=1\\r\\n' not in raw:\n"
        "    sys.exit(1)\n"
    )
    repo, base_sha, _ = make_repo({"config.ini": "placeholder\n"}, {"tests/check.py": test_script})
    # Re-commit with exact CRLF bytes in base and head
    import subprocess
    subprocess.run(["git", "checkout", "-q", base_sha], cwd=repo, check=True)
    (repo / "config.ini").write_bytes(base_bytes)
    subprocess.run(["git", "add", "config.ini"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "base-crlf"], cwd=repo, check=True)
    base_crlf = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()
    (repo / "config.ini").write_bytes(head_bytes)
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests/check.py").write_text(test_script)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "head-crlf"], cwd=repo, check=True)
    head_crlf = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()

    # Mutant leaves file with CRLF; test verifies CRLF is preserved and fails with rc=1 (not rc=2)
    fake_llm.mutants = [{"path": "config.ini", "old": "val=1", "new": "val=9"}]
    rc, out, report = run_cli(
        repo, base_crlf, *llm_args(fake_llm), *SCOPE,
        "--test-cmd", f"{py} tests/check.py",
        head=head_crlf,
    )
    assert rc == 0, report
    assert "VERDICT: REAL" in out
    assert "Mutants: 1/1 killed" in report

    # Verify directly via _attempt that an equivalent mutant retains exact CRLF bytes
    sentinel_script = (
        "import pathlib, sys\n"
        "raw = pathlib.Path('config.ini').read_bytes()\n"
        "assert raw == b'line1=1\\r\\nval=9\\r\\nline3=3\\r\\n', repr(raw)\n"
    )
    (repo / "tests/check_crlf.py").write_text(sentinel_script)
    res = mutants._attempt(
        0, MutantSpec("m1", "config.ini", "val=1", "val=9"),
        repo, repo.parent / "mut-crlf-scratch",
        f"{py} tests/check_crlf.py", lambda: frozenset({"generic-command"}),
        timeout=30, runner="generic",
    )
    assert res.status == "survived", res


# ---------- JUnit observer (--runner junit) ----------

def test_junit_observer_unit_cases(tmp_path):
    assert importlib.util.find_spec("mark_skeptic.junit_observer") is not None
    junit_observer = importlib.import_module("mark_skeptic.junit_observer")
    ok_xml = b'<testsuite name="math" tests="2" failures="0" errors="0" skipped="0"><testcase name="a"/><testcase name="b"/></testsuite>'
    fail_xml = b'<testsuite name="math" tests="2" failures="1" errors="0" skipped="0"><testcase name="a"><failure message="bad"/></testcase><testcase name="b"/></testsuite>'
    err_xml = b'<testsuite name="math" tests="1" failures="0" errors="1" skipped="0"><testcase name="a"><error message="boom"/></testcase></testsuite>'
    zero_xml = b'<testsuite name="math" tests="0" failures="0" errors="0" skipped="0"/>'
    skip_xml = b'<testsuite name="math" tests="1" failures="0" errors="0" skipped="1"><testcase name="a"><skipped/></testcase></testsuite>'
    bad_count_xml = b'<testsuite name="math" tests="3" failures="0" errors="0" skipped="0"><testcase name="a"/></testsuite>'

    r_ok = junit_observer.classify_junit_xml(0, "", [("r.xml", ok_xml)])
    assert r_ok.ok and r_ok.cases == frozenset({"math#a", "math#b"})

    r_fail = junit_observer.classify_junit_xml(1, "", [("r.xml", fail_xml)])
    assert r_fail.outcome == "assertion" and r_fail.cases == frozenset({"math#a", "math#b"})

    for rc, xml in [
        (1, err_xml),
        (0, zero_xml),
        (0, skip_xml),
        (0, bad_count_xml),
        (0, fail_xml),
        (1, ok_xml),
    ]:
        r = junit_observer.classify_junit_xml(rc, "", [("r.xml", xml)])
        assert r.outcome == "incomplete" and not r.ok

    # Missing junit_dir and no env var -> incomplete
    assert junit_observer.observe(tmp_path, "true", 30, env={}).outcome == "incomplete"
    # Traversal outside work -> incomplete
    assert junit_observer.observe(tmp_path, "true", 30, env={}, junit_dir="../outside").outcome == "incomplete"
    # Non-existent dir that command doesn't create -> incomplete
    assert junit_observer.observe(tmp_path, "true", 30, env={}, junit_dir="missing-dir").outcome == "incomplete"


def test_junit_observer_env_var_and_cli_end_to_end(make_repo, run_cli, fake_llm, monkeypatch):
    py = sys.executable
    runner_py = (
        "import pathlib, sys\n"
        "val = pathlib.Path('calc.txt').read_text().strip()\n"
        "out = pathlib.Path('reports/out.xml')\n"
        "out.parent.mkdir(parents=True, exist_ok=True)\n"
        "if val == 'add':\n"
        "    out.write_text('<testsuite name=\"calc\" tests=\"2\" failures=\"0\" errors=\"0\" skipped=\"0\">"
        "<testcase name=\"t1\"/><testcase name=\"t2\"/></testsuite>')\n"
        "    sys.exit(0)\n"
        "out.write_text('<testsuite name=\"calc\" tests=\"2\" failures=\"1\" errors=\"0\" skipped=\"0\">"
        "<testcase name=\"t1\"><failure message=\"wrong\"/></testcase><testcase name=\"t2\"/></testsuite>')\n"
        "sys.exit(1)\n"
    )
    repo, base_sha, head_sha = make_repo(
        {"calc.txt": "sub\n"},
        {"calc.txt": "add\n", "tests/run_junit.py": runner_py},
    )
    fake_llm.mutants = [{"path": "calc.txt", "old": "add", "new": "mul"}]

    # Auto-selects junit when --junit-dir is explicitly passed with non-java --test-cmd
    rc, out, report = run_cli(
        repo, base_sha, *llm_args(fake_llm), *SCOPE,
        "--test-cmd", f"{py} tests/run_junit.py",
        "--junit-dir", "reports",
        "--baseline-count", "2",
        head=head_sha,
    )
    assert rc == 0, report
    assert "VERDICT: REAL" in out
    assert "2 passed (baseline 2)" in report
    assert "Mutants: 1/1 killed" in report

    # Baseline drop fails gate
    rc_drop, _, report_drop = run_cli(
        repo, base_sha, "--no-llm", "--allow-deterministic-only", *SCOPE,
        "--runner", "junit",
        "--test-cmd", f"{py} tests/run_junit.py",
        "--junit-dir", "reports",
        "--baseline-count", "5",
        head=head_sha,
    )
    assert rc_drop == 1
    assert "below the baseline of 5" in report_drop

    # Env var fallback MARK_SKEPTIC_JUNIT_DIR works with explicit --runner junit
    monkeypatch.setenv("MARK_SKEPTIC_JUNIT_DIR", "reports")
    rc_env, _, report_env = run_cli(
        repo, base_sha, "--no-llm", "--allow-deterministic-only", *SCOPE,
        "--runner", "junit",
        "--test-cmd", f"{py} tests/run_junit.py",
        head=head_sha,
    )
    assert rc_env == 0, report_env


# ---------- TAP observer (--runner tap) ----------

def test_tap_observer_strict_parsing():
    assert importlib.util.find_spec("mark_skeptic.tap_observer") is not None
    tap_observer = importlib.import_module("mark_skeptic.tap_observer")
    tap13 = "TAP version 13\n1..2\nok 1 - adds\nok 2 - subs\n"
    r13 = tap_observer.classify_tap(0, tap13)
    assert r13.ok and r13.cases == frozenset({"adds", "subs"})

    tap14_sub = (
        "TAP version 14\n"
        "# Subtest: math\n"
        "    1..2\n"
        "    ok 1 - pos\n"
        "    ok 2 - neg\n"
        "ok 1 - math\n"
        "ok 2 - skipped # SKIP not needed\n"
        "1..2\n"
    )
    r14 = tap_observer.classify_tap(0, tap14_sub)
    assert r14.ok and r14.cases == frozenset({"math"})

    tap_fail = (
        "TAP version 14\n"
        "1..2\n"
        "not ok 1 - adds\n"
        "  ---\n"
        "  message: expected 5\n"
        "  ...\n"
        "ok 2 - subs\n"
    )
    rf = tap_observer.classify_tap(1, tap_fail)
    assert rf.outcome == "assertion" and rf.cases == frozenset({"adds", "subs"})

    # Rejects malformed, 1..0, non-monotonic, Bail out!, all-skipped, rc mismatch, truncated YAML
    bad_cases = [
        (0, ""),
        (0, "TAP version 12\n1..1\nok 1 - a\n"),
        (0, "TAP version 14\n1..0\n"),
        (0, "TAP version 14\n1..2\nok 1 - a\nok 3 - b\n"),
        (0, "TAP version 14\n1..2\nok 1 - a\n"),
        (0, "TAP version 14\n1..1\nok 1 - a\n1..1\n"),
        (0, "TAP version 14\nok 1 - a\n1..2\nok 2 - b\n"),
        (1, "TAP version 14\n1..2\nok 1 - a\nBail out! db down\n"),
        (0, "TAP version 14\n1..1\nok 1 - only skipped # SKIP\n"),
        (0, tap_fail),
        (1, tap13),
        (0, "TAP version 14\n1..1\nok 1 - a\n  ---\n  key: val\n"),
        (127, tap_fail),
    ]
    for rc, stream in bad_cases:
        res = tap_observer.classify_tap(rc, stream)
        assert res.outcome == "incomplete" and not res.ok, (rc, stream)


def test_tap_runner_end_to_end_and_gate_baseline(make_repo, run_cli, fake_llm):
    py = sys.executable
    tap_script = (
        "import pathlib, sys\n"
        "v = pathlib.Path('op.txt').read_text().strip()\n"
        "print('TAP version 14')\n"
        "print('1..2')\n"
        "if v == 'add':\n"
        "    print('ok 1 - positive')\n"
        "    print('ok 2 - negative')\n"
        "    sys.exit(0)\n"
        "print('not ok 1 - positive')\n"
        "print('ok 2 - negative')\n"
        "sys.exit(1)\n"
    )
    repo, base_sha, head_sha = make_repo(
        {"op.txt": "sub\n"},
        {"op.txt": "add\n", "tests/run_tap.py": tap_script},
    )
    fake_llm.mutants = [{"path": "op.txt", "old": "add", "new": "mul"}]
    rc, out, report = run_cli(
        repo, base_sha, *llm_args(fake_llm), *SCOPE,
        "--runner", "tap",
        "--test-cmd", f"{py} tests/run_tap.py",
        "--baseline-count", "2",
        head=head_sha,
    )
    assert rc == 0, report
    assert "VERDICT: REAL" in out
    assert "2 passed (baseline 2)" in report
    assert "Mutants: 1/1 killed" in report

    rc_drop, _, report_drop = run_cli(
        repo, base_sha, "--no-llm", "--allow-deterministic-only", *SCOPE,
        "--runner", "tap",
        "--test-cmd", f"{py} tests/run_tap.py",
        "--baseline-count", "3",
        head=head_sha,
    )
    assert rc_drop == 1
    assert "below the baseline of 3" in report_drop


# ---------- Node structured gate baseline ----------

@pytest.mark.skipif(not HAS_NODE, reason="node is not installed")
def test_node_gate_structured_baseline_count(tmp_path):
    (tmp_path / "sample.test.mjs").write_text(
        'import { test } from "node:test";\n'
        'test("one", () => {});\n'
        'test("two", () => {});\n'
        'test.skip("three", () => {});\n'
    )
    g_ok = gate.run_gate(tmp_path, "node --test sample.test.mjs", baseline_count=2, runner="node")
    assert g_ok.passed and g_ok.count == 2 and g_ok.dropped == 0
    g_drop = gate.run_gate(tmp_path, "node --test sample.test.mjs", baseline_count=3, runner="node")
    assert not g_drop.passed and g_drop.count == 2 and g_drop.dropped == 1


# ---------- git clean -fdxq isolation ----------

def test_restore_git_clean_fdxq_purges_ignored_build_artifacts(make_repo):
    repo, _, _ = make_repo(
        {".gitignore": "build/\ntarget/\nCMakeCache.txt\n*.o\n", "main.c": "int main(void){return 0;}\n"},
        {"main.c": "int main(void){return 1;}\n"},
    )
    for rel in ("build/app.o", "target/out.bin", "CMakeCache.txt", "stale.o"):
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("stale")
    red_first.restore(repo)
    for rel in ("build", "target", "CMakeCache.txt", "stale.o"):
        assert not (repo / rel).exists()
    assert (repo / "main.c").is_file()


def test_git_clean_fdxq_prevents_stale_build_poisoning_between_gate_and_red_first(make_repo, run_cli):
    py = sys.executable
    # Test command checks that no gitignored stale artifact from an earlier run survived
    test_script = (
        "import pathlib, sys\n"
        "cache = pathlib.Path('build/cache.txt')\n"
        "if cache.exists():\n"
        "    # If stale artifact from gate survived, wrongly return 0 even on reverted base!\n"
        "    sys.exit(0)\n"
        "cache.parent.mkdir(parents=True, exist_ok=True)\n"
        "cache.write_text('built')\n"
        "val = pathlib.Path('val.txt').read_text().strip()\n"
        "sys.exit(0 if val == 'good' else 1)\n"
    )
    repo, base_sha, head_sha = make_repo(
        {".gitignore": "build/\n", "val.txt": "bad\n"},
        {"val.txt": "good\n", "tests/check.py": test_script},
    )
    rc, out, report = run_cli(
        repo, base_sha, "--no-llm", "--allow-deterministic-only", *SCOPE,
        "--test-cmd", f"{py} tests/check.py",
        head=head_sha,
    )
    assert rc == 0, report
    assert "VERDICT: REAL" in out


# ---------- --mutant-workers ----------

@pytest.mark.parametrize("bad_workers", ["0", "-2", "17", "abc"])
def test_mutant_workers_rejects_out_of_range_with_exit_3(bad_workers):
    with pytest.raises(SystemExit) as exc:
        cli.build_parser().parse_args(["--base", "HEAD", "--mutant-workers", bad_workers])
    assert exc.value.code == 3


def test_mutant_workers_bounds_and_end_to_end(make_repo, run_cli, fake_llm):
    assert "--mutant-workers" in cli.build_parser().format_help()
    args = cli.build_parser().parse_args(["--base", "HEAD", "--mutant-workers", "16"])
    assert args.mutant_workers == 16
    args_def = cli.build_parser().parse_args(["--base", "HEAD"])
    assert args_def.mutant_workers is None
    assert mutants.default_mutant_workers("pytest") == 4
    assert mutants.default_mutant_workers("unity") == 1

    repo, base_sha, head_sha = make_repo(
        {"calc.sh": "add() {\n  echo $(( $1 - $2 ))\n}\n"},
        {"calc.sh": "add() {\n  res=$(( $1 + $2 ))\n  echo \"$res\"\n}\n",
         "tests/run.sh": '. ./calc.sh\n[ "$(add 2 3)" = "5" ] || exit 1\n[ "$(add -1 4)" = "3" ] || exit 1\n'},
    )
    fake_llm.mutants = [
        {"path": "calc.sh", "old": "$1 + $2", "new": "$1 * $2"},
        {"path": "calc.sh", "old": "$1 + $2", "new": "$1 - $2"},
    ]
    rc, out, report = run_cli(
        repo, base_sha, *llm_args(fake_llm), *SCOPE,
        "--test-cmd", "sh tests/run.sh",
        "--mutant-workers", "2",
        head=head_sha,
    )
    assert rc == 0, report
    assert "VERDICT: REAL" in out
    assert "Mutants: 2/2 killed" in report


# ---------- Gate build_cmd failure ----------

def test_gate_build_cmd_failure_and_timeout(tmp_path):
    assert "build_cmd" in inspect.signature(gate.run_gate).parameters
    g1 = gate.run_gate(tmp_path, "exit 0", build_cmd="exit 2", runner="generic")
    assert not g1.passed and "gate build failed" in g1.detail
    g2 = gate.run_gate(tmp_path, "exit 0", build_cmd="sleep 5", build_timeout=0.2, runner="generic")
    assert not g2.passed and "gate build timed out" in g2.detail


# ---------- Unused import / env sanity ----------

def test_help_lists_new_flags_and_runners(capsys):
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["--help"])
    out = capsys.readouterr().out
    for token in ("--test-globs", "--build-cmd", "--build-timeout", "--junit-dir", "--mutant-workers", "junit", "tap"):
        assert token in out
    assert Path(os.getcwd()).exists()
