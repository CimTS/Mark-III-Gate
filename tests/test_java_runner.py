"""Native Java / JUnit XML runner tests (Gradle, Maven, strict JUnit XML classification)."""
from __future__ import annotations

import hashlib
import html
import shutil
from pathlib import Path

import pytest
from conftest import BASE_CALC, FIXED_CALC, GOOD_TEST

from mark_skeptic import cli, gate, java_observer, mutants, scope

JAVAC = shutil.which("javac")
GRADLE = shutil.which("gradle")
MVN = shutil.which("mvn")


def _has_cached_junit(root: Path) -> bool:
    return root.is_dir() and any(root.rglob("*junit-jupiter*.jar"))


HAS_GRADLE_JUNIT = bool(JAVAC and GRADLE and _has_cached_junit(Path.home() / ".gradle" / "caches"))
HAS_MAVEN_JUNIT = bool(JAVAC and MVN and _has_cached_junit(Path.home() / ".m2" / "repository"))

needs_real_gradle = pytest.mark.skipif(
    not HAS_GRADLE_JUNIT,
    reason="requires javac, gradle on PATH, and cached junit-jupiter jars in ~/.gradle/caches",
)
needs_real_maven = pytest.mark.skipif(
    not HAS_MAVEN_JUNIT,
    reason="requires javac, mvn on PATH, and cached junit-jupiter jars in ~/.m2/repository",
)

SCOPE = ("--allowed-globs", "*")

BASE_JAVA = """package com.example;

public class Calculator {
    public static int add(int a, int b) {
        return a - b;
    }
}
"""

FIXED_JAVA = """package com.example;

public class Calculator {
    public static int add(int a, int b) {
        return a + b;
    }
}
"""

JAVA_TEST = """package com.example;

import org.junit.jupiter.api.Test;
import static org.junit.jupiter.api.Assertions.assertEquals;

public class CalculatorTest {
    @Test
    void addsPositiveNumbers() {
        assertEquals(5, Calculator.add(2, 3));
    }

    @Test
    void addsNegativeNumbers() {
        assertEquals(3, Calculator.add(-1, 4));
    }
}
"""

PASS_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<testsuite name="com.example.CalculatorTest" tests="2" skipped="0" failures="0" errors="0">
  <testcase name="addsPositiveNumbers()" classname="com.example.CalculatorTest" time="0.004"/>
  <testcase name="addsNegativeNumbers()" classname="com.example.CalculatorTest" time="0.001"/>
</testsuite>
"""

FAIL_ASSERTION_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<testsuite name="com.example.CalculatorTest" tests="2" skipped="0" failures="1" errors="0">
  <testcase name="addsPositiveNumbers()" classname="com.example.CalculatorTest" time="0.004">
    <failure message="expected: &lt;5&gt; but was: &lt;-1&gt;" type="org.opentest4j.AssertionFailedError">org.opentest4j.AssertionFailedError: expected: &lt;5&gt; but was: &lt;-1&gt;
    at com.example.CalculatorTest.addsPositiveNumbers(CalculatorTest.java:9)</failure>
  </testcase>
  <testcase name="addsNegativeNumbers()" classname="com.example.CalculatorTest" time="0.001"/>
</testsuite>
"""

JAVA_MUT_KILL = [{"path": "src/main/java/com/example/Calculator.java", "old": "return a + b;", "new": "return a * b;"}]
JAVA_MUT_SURVIVE = [{"path": "src/main/java/com/example/Calculator.java", "old": "return a + b;", "new": "return b + a;"}]
JAVA_MUT_NOCOMPILE = [{"path": "src/main/java/com/example/Calculator.java", "old": "return a + b;", "new": "return a + ;"}]
JAVA_MUT_TESTFILE = [{"path": "src/test/java/com/example/CalculatorTest.java", "old": "assertEquals(5,", "new": "assertEquals(99,"}]


def llm_args(fake_llm):
    return ("--llm-url", fake_llm.url, "--llm-model", "fake")


def _fake_runner_script(report_rel: str, mode: str = "normal") -> str:
    """Self-contained Python executable simulating ./gradlew or ./mvnw JUnit XML emission."""
    return rf"""#!/usr/bin/env python3
import os
import pathlib
import sys

root = pathlib.Path.cwd()
calc = (root / "src/main/java/com/example/Calculator.java").read_text(encoding="utf-8")
report = root / {report_rel!r}
report.parent.mkdir(parents=True, exist_ok=True)
mode = {mode!r}

if "return a + ;" in calc or "SYNTAX_BROKEN" in calc:
    sys.stderr.write("error: illegal start of expression\n")
    sys.exit(1)

if mode == "compile_fail_on_base" and "return a - b;" in calc:
    sys.stderr.write("error: cannot find symbol: method add(int,int)\n")
    sys.exit(1)

if mode == "missing_xml":
    sys.exit(1 if "return a - b;" in calc else 0)

if mode == "zero_tests":
    report.write_text('<?xml version="1.0"?><testsuite name="empty" tests="0" failures="0" errors="0" skipped="0"/>', encoding="utf-8")
    sys.exit(0)

if mode == "all_skipped":
    report.write_text('''<?xml version="1.0"?>
<testsuite name="com.example.CalculatorTest" tests="2" skipped="2" failures="0" errors="0">
  <testcase name="addsPositiveNumbers()" classname="com.example.CalculatorTest"><skipped/></testcase>
  <testcase name="addsNegativeNumbers()" classname="com.example.CalculatorTest"><skipped/></testcase>
</testsuite>''', encoding="utf-8")
    sys.exit(0)

if mode == "malformed_xml":
    report.write_text("<testsuite><testcase", encoding="utf-8")
    sys.exit(1 if "return a - b;" in calc else 0)

if mode == "stale_backdated":
    report.write_text('''<?xml version="1.0"?>
<testsuite name="com.example.CalculatorTest" tests="2" skipped="0" failures="1" errors="0">
  <testcase name="addsPositiveNumbers()" classname="com.example.CalculatorTest">
    <failure type="org.opentest4j.AssertionFailedError">expected 5</failure>
  </testcase>
  <testcase name="addsNegativeNumbers()" classname="com.example.CalculatorTest"/>
</testsuite>''', encoding="utf-8")
    os.utime(report, (946684800, 946684800))
    sys.exit(1 if "return a - b;" in calc else 0)

if mode == "mismatched_cases":
    if "return a - b;" in calc:
        report.write_text('''<?xml version="1.0"?>
<testsuite name="com.example.CalculatorTest" tests="1" skipped="0" failures="1" errors="0">
  <testcase name="addsPositiveNumbers()" classname="com.example.CalculatorTest">
    <failure type="org.opentest4j.AssertionFailedError">expected 5</failure>
  </testcase>
</testsuite>''', encoding="utf-8")
        sys.exit(1)
    report.write_text('''<?xml version="1.0"?>
<testsuite name="com.example.CalculatorTest" tests="2" skipped="0" failures="0" errors="0">
  <testcase name="addsPositiveNumbers()" classname="com.example.CalculatorTest"/>
  <testcase name="addsNegativeNumbers()" classname="com.example.CalculatorTest"/>
</testsuite>''', encoding="utf-8")
    sys.exit(0)

if "return a - b;" in calc or "return a * b;" in calc:
    report.write_text('''<?xml version="1.0" encoding="UTF-8"?>
<testsuite name="com.example.CalculatorTest" tests="2" skipped="0" failures="1" errors="0">
  <testcase name="addsPositiveNumbers()" classname="com.example.CalculatorTest" time="0.004">
    <failure message="expected: &lt;5&gt; but was: &lt;-1&gt;" type="org.opentest4j.AssertionFailedError">org.opentest4j.AssertionFailedError: expected: &lt;5&gt; but was: &lt;-1&gt;</failure>
  </testcase>
  <testcase name="addsNegativeNumbers()" classname="com.example.CalculatorTest" time="0.001"/>
</testsuite>''', encoding="utf-8")
    sys.exit(1)

if "return a + b;" in calc or "return b + a;" in calc:
    report.write_text('''<?xml version="1.0" encoding="UTF-8"?>
<testsuite name="com.example.CalculatorTest" tests="2" skipped="0" failures="0" errors="0">
  <testcase name="addsPositiveNumbers()" classname="com.example.CalculatorTest" time="0.004"/>
  <testcase name="addsNegativeNumbers()" classname="com.example.CalculatorTest" time="0.001"/>
</testsuite>''', encoding="utf-8")
    sys.exit(0)

sys.stderr.write("unexpected source\n")
sys.exit(1)
"""


def _make_java_repo(make_repo, *, build_tool: str = "gradle", mode: str = "normal", extra_base=None, extra_head=None):
    if build_tool == "gradle":
        wrapper = "gradlew"
        report_rel = "build/test-results/test/TEST-com.example.CalculatorTest.xml"
        marker = {"build.gradle": "plugins { id 'java' }\n"}
    else:
        wrapper = "mvnw"
        report_rel = "target/surefire-reports/TEST-com.example.CalculatorTest.xml"
        marker = {"pom.xml": "<project/>\n"}
    base = {
        **marker,
        wrapper: _fake_runner_script(report_rel, mode=mode),
        "src/main/java/com/example/Calculator.java": BASE_JAVA,
        **(extra_base or {}),
    }
    head = {
        "src/main/java/com/example/Calculator.java": FIXED_JAVA,
        "src/test/java/com/example/CalculatorTest.java": JAVA_TEST,
        **(extra_head or {}),
    }
    repo, base_sha, head_sha = make_repo(base, head)
    return repo, base_sha, head_sha, wrapper


# ---------- runner selection & path classification ----------

@pytest.mark.parametrize("requested,changed,test_cmd,want", [
    ("auto", ("src/main/java/Calc.java", "src/test/java/CalcTest.java"), None, "java"),
    ("auto", ("src/main/java/Calc.java", "src/it/java/CalcIT.java"), None, "java"),
    ("auto", ("src/main/java/Calc.java",), "./gradlew test", "java"),
    ("auto", ("src/main/java/Calc.java",), "gradle test --rerun-tasks", "java"),
    ("auto", ("src/main/java/Calc.java",), "./mvnw test", "java"),
    ("auto", ("src/main/java/Calc.java",), "mvn -q test", "java"),
    ("java", ("calc.py", "tests/test_calc.py", "src/main/java/Calc.java"), None, "java"),
    ("java", ("foo.mjs", "tests/foo.test.mjs"), "node --test", "java"),
])
def test_java_runner_selection(requested, changed, test_cmd, want):
    assert cli.select_runner(requested, changed, test_cmd) == want


def test_java_auto_selection_from_build_markers(tmp_path):
    (tmp_path / "pom.xml").write_text("<project/>")
    assert cli.select_runner("auto", ("src/main/java/Calc.java",), None, work=tmp_path) == "java"
    assert cli.select_runner("auto", ("src/main/java/Calc.java",), "cargo test", work=tmp_path) == "generic"


def test_help_lists_java_runner(capsys):
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["--help"])
    out = capsys.readouterr().out
    assert "java" in out and "--runner" in out


@pytest.mark.parametrize("path,is_test", [
    ("src/main/java/com/example/Calculator.java", False),
    ("sub/src/main/java/com/example/Service.java", False),
    ("src/test/java/com/example/CalculatorTest.java", True),
    ("src/test/java/com/example/Helper.java", True),
    ("src/it/java/com/example/CalculatorIT.java", True),
    ("com/example/CalculatorTest.java", True),
    ("com/example/CalculatorTests.java", True),
    ("com/example/CalculatorIT.java", True),
    ("com/example/TestCalculator.java", True),
])
def test_java_test_path_classification(path, is_test):
    assert scope.is_java_test_path(path) is is_test
    assert scope.is_language_test_path(path) is is_test


def test_java_production_files_exclude_tests():
    changed = (
        "src/main/java/com/example/Calculator.java",
        "src/test/java/com/example/CalculatorTest.java",
        "src/it/java/com/example/CalculatorIT.java",
    )
    assert mutants.production_files(changed, runner="java") == ("src/main/java/com/example/Calculator.java",)


# ---------- JUnit XML parser & strict classification ----------

def test_junit_xml_pass_and_parameterized_ids():
    xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<testsuites>
  <testsuite name="com.example.CalcTest" tests="3" skipped="1" failures="0" errors="0">
    <testcase name="adds(int, int)[1]" classname="com.example.CalcTest"/>
    <testcase name="adds(int, int)[2]" classname="com.example.CalcTest"/>
    <testcase name="ignoredCase()" classname="com.example.CalcTest"><skipped/></testcase>
  </testsuite>
</testsuites>
"""
    res = java_observer.classify_junit_xml(0, "", [("TEST.xml", xml)])
    assert res.ok
    assert res.outcome == "pass"
    assert res.cases == frozenset({
        "com.example.CalcTest#adds(int, int)[1]",
        "com.example.CalcTest#adds(int, int)[2]",
    })


@pytest.mark.parametrize("ftype,body", [
    ("org.opentest4j.AssertionFailedError", "expected: <5> but was: <-1>"),
    ("java.lang.AssertionError", "expected true"),
    ("org.junit.ComparisonFailure", "expected:<[a]> but was:<[b]>"),
    ("org.opentest4j.MultipleFailuresError", "Multiple Failures (2 failures)"),
    ("", "java.lang.AssertionError: expected 5"),
])
def test_junit_xml_verified_assertion_types(ftype, body):
    attr = f' type="{ftype}"' if ftype else ""
    xml = (
        f'<testsuite name="S" tests="1" failures="1" errors="0" skipped="0">'
        f'<testcase classname="com.example.T" name="check()">'
        f'<failure{attr}>{html.escape(body)}</failure></testcase></testsuite>'
    ).encode()
    res = java_observer.classify_junit_xml(1, "", [("TEST.xml", xml)])
    assert res.outcome == "assertion"
    assert res.cases == frozenset({"com.example.T#check()"})


@pytest.mark.parametrize("tc_xml", [
    '<testcase classname="com.example.T" name="x()"><error type="java.lang.NullPointerException">boom</error></testcase>',
    '<testcase classname="com.example.T" name="x()"><failure type="java.lang.NullPointerException">boom</failure></testcase>',
    '<testcase classname="com.example.T" name="x()"><failure type="java.lang.ExceptionInInitializerError">boom</failure></testcase>',
    '<testcase classname="com.example.T" name="x()"><failure type="java.lang.NoClassDefFoundError">missing</failure></testcase>',
    '<testcase classname="com.example.T" name="initializationError"><failure type="java.lang.AssertionError">init</failure></testcase>',
    '<testcase classname="com.example.T" name="@BeforeAll"><failure type="java.lang.AssertionError">hook</failure></testcase>',
    '<testcase classname="com.example.T" name="x()"><failure/></testcase>',
])
def test_junit_xml_rejects_errors_lifecycle_and_non_assertions(tc_xml):
    is_err = "<error" in tc_xml
    xml = (
        f'<testsuite name="S" tests="1" failures="{0 if is_err else 1}" errors="{1 if is_err else 0}" skipped="0">'
        f'{tc_xml}</testsuite>'
    ).encode()
    res = java_observer.classify_junit_xml(1, "", [("TEST.xml", xml)])
    assert res.outcome == "incomplete"


@pytest.mark.parametrize("rc,xml", [
    (0, b""),
    (0, b"<not-junit/>"),
    (0, b"<testsuite><testcase"),
    (0, b'<testsuite name="S" tests="0" failures="0" errors="0" skipped="0"/>'),
    (0, b'<testsuite name="S" tests="1" failures="0" errors="0" skipped="1"><testcase classname="C" name="a"><skipped/></testcase></testsuite>'),
    (0, b'<testsuite name="S" tests="2" failures="0" errors="0" skipped="0"><testcase classname="C" name="a"/></testsuite>'),
    (0, b'<testsuite name="S" tests="2" failures="0" errors="0" skipped="0"><testcase classname="C" name="a"/><testcase classname="C" name="a"/></testsuite>'),
    (0, b'<testsuite name="S" tests="1" failures="0" errors="0" skipped="0"><testcase classname="" name="a"/></testsuite>'),
    (0, FAIL_ASSERTION_XML),
    (1, PASS_XML),
    (127, FAIL_ASSERTION_XML),
    (124, FAIL_ASSERTION_XML),
])
def test_junit_xml_rejects_malformed_inconsistent_and_empty(rc, xml):
    res = java_observer.classify_junit_xml(rc, "", [("TEST.xml", xml)])
    assert res.outcome == "incomplete"
    assert not res.ok


def test_observe_cleans_stale_xml_and_rejects_backdated_xml(tmp_path):
    stale = tmp_path / "build/test-results/test/TEST-Stale.xml"
    stale.parent.mkdir(parents=True)
    stale.write_bytes(PASS_XML)

    r1 = java_observer.observe(tmp_path, "true", timeout=30)
    assert r1.outcome == "incomplete"
    assert not stale.exists()

    cmd = (
        "python3 -c 'import os, pathlib; "
        "p = pathlib.Path(\"build/test-results/test/TEST-Old.xml\"); "
        "p.parent.mkdir(parents=True, exist_ok=True); "
        "p.write_text(\"<testsuite tests=\\\"1\\\" failures=\\\"0\\\" errors=\\\"0\\\" skipped=\\\"0\\\">"
        "<testcase classname=\\\"C\\\" name=\\\"a\\\"/></testsuite>\"); "
        "os.utime(p, (946684800, 946684800))'"
    )
    r2 = java_observer.observe(tmp_path, cmd, timeout=30)
    assert r2.outcome == "incomplete"


# ---------- End-to-end Mark III CLI tests ----------

@pytest.mark.parametrize("build_tool", ["gradle", "maven"])
def test_java_bug_fix_real_deterministic_offline(make_repo, tmp_path, build_tool):
    repo, base_sha, head_sha, wrapper = _make_java_repo(make_repo, build_tool=build_tool)
    out = tmp_path / f"verdict-{build_tool}.md"
    rc = cli.main([
        "--repo", str(repo), "--base", base_sha, "--head", head_sha,
        "--runner", "java",
        "--test-cmd", f"python3 {wrapper} test",
        "--gate-cmd", f"python3 {wrapper} test",
        "--baseline-count", "2",
        *SCOPE, "--no-llm", "--allow-deterministic-only",
        "--no-competing-check", "--out", str(out),
    ])
    assert rc == 0
    text = out.read_text()
    assert "VERDICT: REAL" in text
    assert "2 passed (baseline 2)" in text


def test_java_closes_generic_false_credit_on_compile_failure(make_repo, tmp_path):
    """Reverted tree fails compilation (nonzero exit, no fresh XML): generic credits it, java rejects it."""
    repo, base_sha, head_sha, wrapper = _make_java_repo(make_repo, build_tool="gradle", mode="compile_fail_on_base")
    out_generic = tmp_path / "generic.md"
    rc_generic = cli.main([
        "--repo", str(repo), "--base", base_sha, "--head", head_sha,
        "--runner", "generic",
        "--test-cmd", f"python3 {wrapper} test",
        "--no-gate", *SCOPE, "--no-llm", "--allow-deterministic-only",
        "--no-competing-check", "--out", str(out_generic),
    ])
    assert rc_generic == 0

    out_java = tmp_path / "java.md"
    rc_java = cli.main([
        "--repo", str(repo), "--base", base_sha, "--head", head_sha,
        "--runner", "java",
        "--test-cmd", f"python3 {wrapper} test",
        "--no-gate", *SCOPE, "--no-llm", "--allow-deterministic-only",
        "--no-competing-check", "--out", str(out_java),
    ])
    assert rc_java == 1
    assert "VERDICT: WEAK" in out_java.read_text()


def test_java_mutants_killed_survived_noncompiling_and_test_excluded(make_repo, fake_llm, tmp_path):
    repo, base_sha, head_sha, wrapper = _make_java_repo(make_repo, build_tool="gradle")
    common = [
        "--repo", str(repo), "--base", base_sha, "--head", head_sha,
        "--runner", "java",
        "--test-cmd", f"python3 {wrapper} test",
        "--gate-cmd", f"python3 {wrapper} test",
        *SCOPE, *llm_args(fake_llm), "--no-competing-check",
    ]

    fake_llm.mutants = JAVA_MUT_KILL
    out_kill = tmp_path / "kill.md"
    assert cli.main([*common, "--out", str(out_kill)]) == 0
    assert "killed" in out_kill.read_text()

    fake_llm.mutants = JAVA_MUT_SURVIVE
    out_surv = tmp_path / "survive.md"
    assert cli.main([*common, "--out", str(out_surv)]) == 1
    assert "survived" in out_surv.read_text()

    fake_llm.mutants = JAVA_MUT_NOCOMPILE
    out_nc = tmp_path / "nocompile.md"
    assert cli.main([*common, "--out", str(out_nc)]) == 1
    nc_text = out_nc.read_text()
    assert "VERDICT: WEAK" in nc_text
    assert "mutant m1 error" in nc_text and "no completed behavioral failure" in nc_text

    fake_llm.mutants = JAVA_MUT_TESTFILE
    out_tf = tmp_path / "testfile.md"
    assert cli.main([*common, "--out", str(out_tf)]) == 1
    assert "invalid" in out_tf.read_text()


@pytest.mark.parametrize("mode", [
    "missing_xml",
    "zero_tests",
    "all_skipped",
    "malformed_xml",
    "stale_backdated",
    "mismatched_cases",
])
def test_java_failure_modes_rejected_as_weak(make_repo, tmp_path, mode):
    repo, base_sha, head_sha, wrapper = _make_java_repo(make_repo, build_tool="gradle", mode=mode)
    out = tmp_path / f"{mode}.md"
    rc = cli.main([
        "--repo", str(repo), "--base", base_sha, "--head", head_sha,
        "--runner", "java",
        "--test-cmd", f"python3 {wrapper} test",
        "--no-gate", *SCOPE, "--no-llm", "--allow-deterministic-only",
        "--no-competing-check", "--out", str(out),
    ])
    assert rc == 1
    assert "VERDICT: WEAK" in out.read_text()


def test_java_stale_git_tracked_xml_is_cleaned_and_not_trusted(make_repo, tmp_path):
    stale_path = "build/test-results/test/TEST-com.example.CalculatorTest.xml"
    repo, base_sha, head_sha, wrapper = _make_java_repo(
        make_repo,
        build_tool="gradle",
        mode="missing_xml",
        extra_base={stale_path: FAIL_ASSERTION_XML.decode()},
        extra_head={stale_path: PASS_XML.decode()},
    )
    out = tmp_path / "stale-tracked.md"
    rc = cli.main([
        "--repo", str(repo), "--base", base_sha, "--head", head_sha,
        "--runner", "java",
        "--test-cmd", f"python3 {wrapper} test",
        "--no-gate", *SCOPE, "--no-llm", "--allow-deterministic-only",
        "--no-competing-check", "--out", str(out),
    ])
    assert rc == 1
    assert "VERDICT: WEAK" in out.read_text()


def test_java_gate_failure_and_baseline_drop(make_repo, tmp_path):
    repo, base_sha, head_sha, wrapper = _make_java_repo(make_repo, build_tool="maven")

    out_fail = tmp_path / "gate-fail.md"
    rc_fail = cli.main([
        "--repo", str(repo), "--base", base_sha, "--head", head_sha,
        "--runner", "java",
        "--test-cmd", f"python3 {wrapper} test",
        "--gate-cmd", "false",
        *SCOPE, "--no-llm", "--allow-deterministic-only",
        "--no-competing-check", "--out", str(out_fail),
    ])
    assert rc_fail == 1
    assert "gate did not pass" in out_fail.read_text()

    out_drop = tmp_path / "gate-drop.md"
    rc_drop = cli.main([
        "--repo", str(repo), "--base", base_sha, "--head", head_sha,
        "--runner", "java",
        "--test-cmd", f"python3 {wrapper} test",
        "--gate-cmd", f"python3 {wrapper} test",
        "--baseline-count", "5",
        *SCOPE, "--no-llm", "--allow-deterministic-only",
        "--no-competing-check", "--out", str(out_drop),
    ])
    assert rc_drop == 1
    assert "below the baseline of 5" in out_drop.read_text()


def test_java_explicit_runner_wins_in_mixed_language_repo(make_repo, tmp_path):
    repo, base_sha, head_sha, wrapper = _make_java_repo(
        make_repo,
        build_tool="gradle",
        extra_base={"calc.py": BASE_CALC},
        extra_head={"calc.py": FIXED_CALC, "tests/test_calc.py": GOOD_TEST},
    )
    out = tmp_path / "mixed.md"
    rc = cli.main([
        "--repo", str(repo), "--base", base_sha, "--head", head_sha,
        "--runner", "java",
        "--test-cmd", f"python3 {wrapper} test",
        "--gate-cmd", f"python3 {wrapper} test",
        *SCOPE, "--no-llm", "--allow-deterministic-only",
        "--no-competing-check", "--out", str(out),
    ])
    assert rc == 0
    assert "VERDICT: REAL" in out.read_text()


def test_java_deterministic_repeated_report_hashing_no_paths(make_repo, tmp_path):
    repo, base_sha, head_sha, wrapper = _make_java_repo(make_repo, build_tool="gradle")
    tmp1 = tmp_path / "scratch-alpha-111"
    tmp2 = tmp_path / "scratch-beta-222"
    out1 = tmp_path / "r1.md"
    out2 = tmp_path / "r2.md"
    for tmp_dir, out_file in ((tmp1, out1), (tmp2, out2)):
        rc = cli.main([
            "--repo", str(repo), "--base", base_sha, "--head", head_sha,
            "--runner", "java",
            "--test-cmd", f"python3 {wrapper} test",
            "--gate-cmd", f"python3 {wrapper} test",
            "--tmp-root", str(tmp_dir),
            *SCOPE, "--no-llm", "--allow-deterministic-only",
            "--no-competing-check", "--out", str(out_file),
        ])
        assert rc == 0
    b1, b2 = out1.read_bytes(), out2.read_bytes()
    assert b1 == b2
    assert hashlib.sha256(b1).hexdigest() == out1.with_name("r1.md.sha256").read_text().split()[0]
    text = b1.decode()
    assert str(tmp1) not in text
    assert str(tmp2) not in text
    assert str(repo) not in text


def test_java_gate_unit_count_from_junit_xml(tmp_path):
    cmd = (
        "python3 -c 'import pathlib; "
        "p = pathlib.Path(\"target/surefire-reports/TEST-Demo.xml\"); "
        "p.parent.mkdir(parents=True, exist_ok=True); "
        "p.write_text(\"<testsuite tests=\\\"3\\\" failures=\\\"0\\\" errors=\\\"0\\\" skipped=\\\"0\\\">"
        "<testcase classname=\\\"D\\\" name=\\\"a\\\"/>"
        "<testcase classname=\\\"D\\\" name=\\\"b\\\"/>"
        "<testcase classname=\\\"D\\\" name=\\\"c\\\"/></testsuite>\")'"
    )
    res = gate.run_gate(tmp_path, cmd, baseline_count=3, runner="java")
    assert res.passed and res.count == 3 and res.dropped == 0


# ---------- Real JDK / Gradle / Maven integration fixtures ----------

@needs_real_gradle
def test_real_gradle_junit5_integration(make_repo, tmp_path):
    build_gradle = """plugins { id 'java' }
repositories { mavenCentral() }
dependencies {
    testImplementation 'org.junit.jupiter:junit-jupiter:5.10.2'
    testRuntimeOnly 'org.junit.platform:junit-platform-launcher'
}
tasks.test { useJUnitPlatform() }
"""
    repo, base_sha, head_sha = make_repo(
        {"build.gradle": build_gradle, "src/main/java/com/example/Calculator.java": BASE_JAVA},
        {"src/main/java/com/example/Calculator.java": FIXED_JAVA, "src/test/java/com/example/CalculatorTest.java": JAVA_TEST},
    )
    out = tmp_path / "real-gradle.md"
    rc = cli.main([
        "--repo", str(repo), "--base", base_sha, "--head", head_sha,
        "--runner", "java",
        "--test-cmd", "gradle --offline --no-daemon test --rerun-tasks",
        "--gate-cmd", "gradle --offline --no-daemon test --rerun-tasks",
        "--baseline-count", "2",
        *SCOPE, "--no-llm", "--allow-deterministic-only",
        "--no-competing-check", "--out", str(out),
    ])
    assert rc == 0


@needs_real_maven
def test_real_maven_junit5_integration(make_repo, tmp_path):
    pom_xml = """<project xmlns="http://maven.apache.org/POM/4.0.0">
  <modelVersion>4.0.0</modelVersion>
  <groupId>com.example</groupId>
  <artifactId>demo</artifactId>
  <version>1.0.0</version>
  <properties>
    <maven.compiler.source>17</maven.compiler.source>
    <maven.compiler.target>17</maven.compiler.target>
  </properties>
  <dependencies>
    <dependency>
      <groupId>org.junit.jupiter</groupId>
      <artifactId>junit-jupiter</artifactId>
      <version>5.10.2</version>
      <scope>test</scope>
    </dependency>
  </dependencies>
  <build>
    <plugins>
      <plugin>
        <groupId>org.apache.maven.plugins</groupId>
        <artifactId>maven-surefire-plugin</artifactId>
        <version>3.2.5</version>
      </plugin>
    </plugins>
  </build>
</project>
"""
    repo, base_sha, head_sha = make_repo(
        {"pom.xml": pom_xml, "src/main/java/com/example/Calculator.java": BASE_JAVA},
        {"src/main/java/com/example/Calculator.java": FIXED_JAVA, "src/test/java/com/example/CalculatorTest.java": JAVA_TEST},
    )
    out = tmp_path / "real-maven.md"
    rc = cli.main([
        "--repo", str(repo), "--base", base_sha, "--head", head_sha,
        "--runner", "java",
        "--test-cmd", "mvn -o -q test",
        "--gate-cmd", "mvn -o -q test",
        "--baseline-count", "2",
        *SCOPE, "--no-llm", "--allow-deterministic-only",
        "--no-competing-check", "--out", str(out),
    ])
    assert rc == 0
