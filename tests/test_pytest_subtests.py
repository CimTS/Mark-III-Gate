"""Regression tests for pytest 9 native subtests, parent-only baseline counting, and strict JUnit reconciliation."""
from __future__ import annotations

import hashlib
import json
import os
import sys
import textwrap
from pathlib import Path

import pytest

from mark_skeptic import evidence, gate, junit_observer, mutants, red_first
from mark_skeptic.models import MutantSpec
from mark_skeptic.proc import Proc

CASE_A = hashlib.sha256(b"tests/test_sub.py::test_parity").hexdigest()
PROD = "pkg/math_ops.py"
PROD_HASH = hashlib.sha256(PROD.encode()).hexdigest()


def _has_native_subtests() -> bool:
    try:
        import _pytest.subtests  # noqa: F401
    except ImportError:
        return False
    return True


# pytest 8 has no native subtests fixture; those tests only apply to pytest 9+.
needs_native_subtests = pytest.mark.skipif(
    not _has_native_subtests(), reason="requires the pytest 9 native subtests fixture"
)


def _raw_record(rc: int, steps: list[list[str]], *, problems: list[str] | None = None) -> tuple[Proc, bytes]:
    rows = {CASE_A: steps}
    return Proc(rc, ""), json.dumps([rc, problems or [], rows]).encode()


# --- 1. Native pytest 9 subtests: targeted observation, red-first, sibling preservation, mutant killing ---

@needs_native_subtests
def test_native_subtests_passing_counts_parents_not_subtests(tmp_path: Path):
    (tmp_path / "test_parity.py").write_text(textwrap.dedent("""\
        import pytest

        def test_parity(subtests):
            for n in (2, 4, 6):
                with subtests.test(n=n):
                    assert n % 2 == 0

        @pytest.mark.parametrize("base", [10, 20])
        def test_param_with_subtests(subtests, base):
            for delta in (0, 2):
                with subtests.test(delta=delta):
                    assert (base + delta) % 2 == 0
    """))
    cmd = f"{sys.executable} -m pytest -q -p no:cacheprovider test_parity.py"
    res = evidence.observe(tmp_path, cmd, timeout=60)
    assert res.ok, f"expected pass, got outcome={res.outcome} rc={res.rc}\n{res.out}"
    assert res.outcome == "pass"
    # 1 plain parent + 2 parameterized parents = 3 distinct parents (NOT 3 + 7 = 10)
    assert len(res.cases) == 3
    assert res.subtests.passed == 7
    assert res.subtests.failed == 0
    assert res.subtests.skipped == 0


@needs_native_subtests
def test_subtest_red_first_and_later_passing_sibling_preserves_assertion(make_repo, run_cli):
    base_src = "def is_even(n):\n    return n == 4\n"
    fixed_src = "def is_even(n):\n    return n % 2 == 0\n"
    test_src = textwrap.dedent("""\
        from parity import is_even

        def test_parity_subtests(subtests):
            # First subtest fails on base (is_even(2) is False), second sibling passes (is_even(4) is True).
            for n in (2, 4):
                with subtests.test(n=n):
                    assert is_even(n)
    """)
    repo, base, head = make_repo(
        {"parity.py": base_src},
        {"parity.py": fixed_src, "tests/test_parity.py": test_src},
    )
    rc, out, report = run_cli(repo, base, "--no-llm", "--allow-deterministic-only", head=head)
    assert rc == 0, f"expected REAL (rc=0), got rc={rc}\n{out}\n{report}"
    assert "VERDICT: REAL" in report
    assert "reverted outcome assertion" in report


@needs_native_subtests
def test_subtest_assertion_kills_mutant(make_repo, tmp_path: Path):
    base_src = "def is_even(n):\n    return n == 4\n"
    fixed_src = "def is_even(n):\n    return n % 2 == 0\n"
    test_src = textwrap.dedent("""\
        from parity import is_even

        def test_parity_subtests(subtests):
            for n in (2, 4):
                with subtests.test(n=n):
                    assert is_even(n)
    """)
    repo, base, _head = make_repo(
        {"parity.py": base_src},
        {"parity.py": fixed_src, "tests/test_parity.py": test_src},
    )
    cmd = f"{sys.executable} -m pytest -q -p no:cacheprovider tests/test_parity.py"
    baseline = evidence.observe(repo, cmd, timeout=60)
    assert baseline.ok and len(baseline.cases) == 1
    assert baseline.subtests.passed == 2

    spec = MutantSpec(
        id="M1",
        path="parity.py",
        old="return n % 2 == 0",
        new="return n == 4",
    )
    scratch = tmp_path / "mutant-scratch"
    results = mutants.run_mutants(
        [spec],
        ("parity.py", "tests/test_parity.py"),
        repo,
        scratch,
        cmd,
        base,
        timeout=60,
    )
    assert len(results) == 1
    assert results[0].status == "killed", f"expected killed, got {results[0]}"


@needs_native_subtests
def test_explicit_raise_assertionerror_inside_subtest_still_rejected(make_repo, run_cli):
    base_src = "def is_even(n):\n    return False\n"
    fixed_src = "def is_even(n):\n    return n % 2 == 0\n"
    test_src = textwrap.dedent("""\
        from parity import is_even

        def test_forged_subtest(subtests):
            with subtests.test(n=2):
                if not is_even(2):
                    raise AssertionError("forged")
    """)
    repo, base, head = make_repo(
        {"parity.py": base_src},
        {"parity.py": fixed_src, "tests/test_parity.py": test_src},
    )
    rc, out, report = run_cli(repo, base, "--no-llm", "--allow-deterministic-only", head=head)
    assert rc == 1, out
    assert "lacks a verified behavioral failure" in report


# --- 2. Full-suite gate counting: 40 parents + 65 subtests meets floor 40 and fails floor 90 ---

@needs_native_subtests
def test_gate_counts_parents_not_inflated_by_subtests(tmp_path: Path):
    # 40 passing parents total:
    # - 15 plain parents (0 subtests)
    # - 15 parents with 3 subtests each = 45 subtests
    # - 10 parents with 2 subtests each = 20 subtests
    # Total: 40 passing parents, 65 passing subtests.
    (tmp_path / "test_suite.py").write_text(textwrap.dedent("""\
        import pytest

        @pytest.mark.parametrize("i", range(15))
        def test_plain(i):
            assert i >= 0

        @pytest.mark.parametrize("i", range(15))
        def test_three_subtests(subtests, i):
            for j in range(3):
                with subtests.test(j=j):
                    assert i + j >= 0

        @pytest.mark.parametrize("i", range(10))
        def test_two_subtests(subtests, i):
            for j in range(2):
                with subtests.test(j=j):
                    assert i + j >= 0
    """))
    cmd = f"{sys.executable} -m pytest -q -p no:cacheprovider test_suite.py"

    ok = gate.run_gate(tmp_path, cmd, baseline_count=40, runner="pytest")
    assert ok.passed, f"expected floor 40 to pass, got {ok}"
    assert ok.count == 40
    assert ok.dropped == 0
    assert "65 subtests passed" in ok.detail

    fail = gate.run_gate(tmp_path, cmd, baseline_count=90, runner="pytest")
    assert not fail.passed, f"expected floor 90 to fail, got {fail}"
    assert fail.count == 40
    assert fail.dropped == 50
    assert "40 passed, below the baseline of 90" in fail.detail


@needs_native_subtests
def test_gate_with_skipped_tests_and_subtests_counts_only_passing_parents(tmp_path: Path):
    (tmp_path / "test_mixed.py").write_text(textwrap.dedent("""\
        import pytest

        def test_with_subtests(subtests):
            for n in (2, 4):
                with subtests.test(n=n):
                    assert n % 2 == 0

        @pytest.mark.skip(reason="platform skipped")
        def test_skipped_parent():
            assert True
    """))
    cmd = f"{sys.executable} -m pytest -q -p no:cacheprovider test_mixed.py"
    res = gate.run_gate(tmp_path, cmd, baseline_count=1, runner="pytest")
    assert res.passed, res
    assert res.count == 1
    assert "2 subtests passed" in res.detail

    too_high = gate.run_gate(tmp_path, cmd, baseline_count=2, runner="pytest")
    assert not too_high.passed, too_high
    assert too_high.count == 1


def test_passed_count_ignores_subtest_totals():
    assert gate.passed_count("40 passed, 65 subtests passed in 0.12s") == 40
    assert gate.passed_count("65 subtests passed in 0.12s") is None
    assert gate.passed_count("40 passed, 65 passed subtests in 0.12s") == 40


# --- 3. Strict step-sequence & anti-forgery rules in evidence._classify ---

def test_classify_subtest_steps_strict_grammar():
    # Valid: setup + 2 passing subtests + passing parent call + teardown
    proc, raw = _raw_record(0, [
        ["setup", "pass"], ["subtest", "pass"], ["subtest", "pass"], ["call", "pass"], ["teardown", "pass"],
    ])
    res = evidence._classify(proc, raw, (PROD,))
    assert res.ok and res.outcome == "pass" and len(res.cases) == 1
    assert res.subtests.passed == 2 and res.subtests.failed == 0

    # Valid: failing subtest assertion followed by passing sibling subtest
    proc, raw = _raw_record(1, [
        ["setup", "pass"], ["subtest", "assertion"], ["subtest", "pass"], ["call", "pass"], ["teardown", "pass"],
    ])
    res = evidence._classify(proc, raw, (PROD,))
    assert res.outcome == "assertion" and len(res.cases) == 1
    assert res.subtests.passed == 1 and res.subtests.failed == 1

    # Valid: failing subtest with production hash beats assertion
    proc, raw = _raw_record(1, [
        ["setup", "pass"], ["subtest", PROD_HASH], ["subtest", "assertion"], ["call", "pass"], ["teardown", "pass"],
    ])
    res = evidence._classify(proc, raw, (PROD,))
    assert res.outcome == "production" and res.subtests.failed == 2


@pytest.mark.parametrize("rc,steps", [
    # Unexplained extra non-subtest call record
    (0, [["setup", "pass"], ["call", "pass"], ["call", "pass"], ["teardown", "pass"]]),
    # Subtest after parent call
    (0, [["setup", "pass"], ["call", "pass"], ["subtest", "pass"], ["teardown", "pass"]]),
    # Missing parent call (subtests only)
    (0, [["setup", "pass"], ["subtest", "pass"], ["teardown", "pass"]]),
    # Setup error with subtest
    (1, [["setup", "error"], ["subtest", "assertion"], ["call", "pass"], ["teardown", "pass"]]),
    # Teardown error with subtest
    (1, [["setup", "pass"], ["subtest", "assertion"], ["call", "pass"], ["teardown", "error"]]),
    # Skipped subtest in strict (non-gate) mode
    (0, [["setup", "pass"], ["subtest", "skipped"], ["call", "pass"], ["teardown", "pass"]]),
    # Exit-status contradiction: rc=0 with failing subtest
    (0, [["setup", "pass"], ["subtest", "assertion"], ["call", "pass"], ["teardown", "pass"]]),
    # Exit-status contradiction: rc=1 with all passing subtests and passing parent
    (1, [["setup", "pass"], ["subtest", "pass"], ["call", "pass"], ["teardown", "pass"]]),
])
def test_classify_rejects_malformed_extra_or_contradictory_subtest_records(rc, steps):
    proc, raw = _raw_record(rc, steps)
    assert evidence._classify(proc, raw, (PROD,)).outcome == "incomplete"


# --- 4. Strict JUnit XML validation, actionable failure, and corroborated reconciliation ---

def test_ambiguous_junit_xml_fails_closed_with_counts_and_native_pytest_guidance():
    # Pytest 9 writes tests="6" for 2 parents + 4 subtests, with only 2 <testcase> elements.
    xml = (
        b'<?xml version="1.0" encoding="utf-8"?>'
        b'<testsuites name="pytest tests">'
        b'<testsuite name="pytest" errors="0" failures="0" skipped="0" tests="6">'
        b'<testcase classname="test_sub" name="test_parity" time="0.001" />'
        b'<testcase classname="test_sub" name="test_other" time="0.001" />'
        b'</testsuite></testsuites>'
    )
    res = junit_observer.classify_junit_xml(0, "", [("report.xml", xml)])
    assert res.outcome == "incomplete"
    assert not res.ok
    assert "6" in res.detail and "2" in res.detail
    assert "--runner pytest" in res.detail


@needs_native_subtests
def test_ambiguous_junit_xml_in_gate_and_red_first_surfaces_guidance(tmp_path: Path):
    (tmp_path / "test_sub.py").write_text(textwrap.dedent("""\
        def test_parity(subtests):
            for n in (2, 4):
                with subtests.test(n=n):
                    assert n % 2 == 0
    """))
    jdir = tmp_path / "junit"
    jdir.mkdir()
    cmd = f"{sys.executable} -m pytest -q -p no:cacheprovider test_sub.py --junitxml=junit/report.xml"
    g = gate.run_gate(tmp_path, cmd, runner="junit", junit_dir="junit")
    assert not g.passed
    assert "3" in g.detail and "1" in g.detail
    assert "--runner pytest" in g.detail


def test_junit_corroborated_reconciliation_counts_parents_and_rejects_mismatch():
    # 40 parents + 65 subtests = tests="105" declared, 40 concrete <testcase> elements
    tcs = "".join(f'<testcase classname="test_suite" name="test_p{i}" time="0.001" />' for i in range(40))
    xml = (
        f'<?xml version="1.0" encoding="utf-8"?>'
        f'<testsuites><testsuite name="pytest" errors="0" failures="0" skipped="0" tests="105">'
        f'{tcs}</testsuite></testsuites>'
    ).encode()

    # Without corroboration: MUST fail closed
    uncorroborated = junit_observer.classify_junit_xml(0, "", [("r.xml", xml)])
    assert uncorroborated.outcome == "incomplete"

    # With exact same-run corroboration: passes with 40 parents (NOT 105)
    parents = frozenset(f"test_suite#test_p{i}" for i in range(40))
    corr = junit_observer.JUnitCorroboration(
        parent_cases=parents,
        subtests=evidence.SubtestCounts(passed=65),
    )
    ok = junit_observer.classify_junit_xml(0, "", [("r.xml", xml)], corroboration=corr)
    assert ok.ok
    assert len(ok.cases) == 40
    assert ok.subtests.passed == 65

    # Dropped parent (corroboration says 41 parents, XML only has 40): MUST fail closed
    dropped_corr = junit_observer.JUnitCorroboration(
        parent_cases=parents | {"test_suite#test_missing"},
        subtests=evidence.SubtestCounts(passed=64),
    )
    assert junit_observer.classify_junit_xml(0, "", [("r.xml", xml)], corroboration=dropped_corr).outcome == "incomplete"

    # Wrong subtest total (40 + 60 != 105): MUST fail closed
    wrong_total = junit_observer.JUnitCorroboration(
        parent_cases=parents,
        subtests=evidence.SubtestCounts(passed=60),
    )
    assert junit_observer.classify_junit_xml(0, "", [("r.xml", xml)], corroboration=wrong_total).outcome == "incomplete"


def test_junit_rejects_duplicate_parents_stale_xml_and_rc_contradictions(tmp_path: Path):
    # Duplicate testcase in XML
    dup_xml = (
        b'<testsuite name="pytest" tests="2" failures="0" errors="0" skipped="0">'
        b'<testcase classname="t" name="test_a" />'
        b'<testcase classname="t" name="test_a" />'
        b'</testsuite>'
    )
    dup = junit_observer.classify_junit_xml(0, "", [("dup.xml", dup_xml)])
    assert dup.outcome == "incomplete"
    assert "duplicate" in dup.detail.lower()

    # Exit-status contradiction: rc=0 with a <failure>
    rc_mismatch_xml = (
        b'<testsuite name="pytest" tests="1" failures="1" errors="0" skipped="0">'
        b'<testcase classname="t" name="test_a"><failure message="boom">fail</failure></testcase>'
        b'</testsuite>'
    )
    assert junit_observer.classify_junit_xml(0, "", [("f.xml", rc_mismatch_xml)]).outcome == "incomplete"

    # Stale XML (written before command, untouched by command)
    jdir = tmp_path / "junit"
    jdir.mkdir()
    stale = jdir / "old.xml"
    stale.write_bytes(
        b'<testsuite name="pytest" tests="1" failures="0" errors="0" skipped="0">'
        b'<testcase classname="t" name="test_a" /></testsuite>'
    )
    os.utime(stale, (1000, 1000))
    # Command does not rewrite XML (clean_xmls deletes it, so missing -> incomplete)
    assert junit_observer.observe(tmp_path, "true", timeout=30, junit_dir="junit").outcome == "incomplete"


@needs_native_subtests
def test_red_first_ambiguous_junit_xml_surfaces_counts_and_guidance(make_repo):
    base_src = "def is_even(n):\n    return n == 4\n"
    fixed_src = "def is_even(n):\n    return n % 2 == 0\n"
    test_src = textwrap.dedent("""\
        from parity import is_even

        def test_parity_subtests(subtests):
            for n in (2, 4):
                with subtests.test(n=n):
                    assert is_even(n)
    """)
    repo, base, _head = make_repo(
        {"parity.py": base_src},
        {"parity.py": fixed_src, "tests/test_parity.py": test_src},
    )
    (repo / "junit").mkdir()
    cmd = f"{sys.executable} -m pytest -q -p no:cacheprovider tests/test_parity.py --junitxml=junit/report.xml"
    rf = red_first.check(repo, base, ("parity.py", "tests/test_parity.py"), cmd, runner="junit", junit_dir="junit")
    assert not rf.red
    assert rf.reverted_outcome == "incomplete"
    assert "3" in rf.detail and "1" in rf.detail
    assert "--runner pytest" in rf.detail


def test_junit_corroboration_failing_subtest_and_all_skipped_gate_rejection():
    # Failing subtest XML from pytest 9: 1 parent, 1 failed subtest, 1 passed subtest -> tests=3, failures=2
    fail_xml = (
        b'<testsuites><testsuite name="pytest" tests="3" failures="2" errors="0" skipped="0">'
        b'<testcase classname="test_sub" name="test_p"><failure message="bad">fail</failure>'
        b'<failure message="contains 1 failed subtest">contains 1 failed subtest</failure></testcase>'
        b'</testsuite></testsuites>'
    )
    corr = junit_observer.JUnitCorroboration(
        parent_cases=frozenset({"test_sub#test_p"}),
        subtests=evidence.SubtestCounts(passed=1, failed=1),
    )
    res = junit_observer.classify_junit_xml(1, "", [("fail.xml", fail_xml)], corroboration=corr)
    assert res.outcome == "assertion"
    assert len(res.cases) == 1
    assert res.subtests.passed == 1 and res.subtests.failed == 1

    # All-skipped suite in gate mode (allow_skipped=True) must still fail closed as incomplete
    proc, raw = _raw_record(0, [["setup", "skipped"], ["teardown", "pass"]])
    assert evidence._classify(proc, raw, (PROD,), allow_skipped=True).outcome == "incomplete"



# --- pytest-xdist gate commands fall back to the shell summary path ---

@pytest.mark.parametrize("args", [
    ["-n", "2"],
    ["-n2"],
    ["-n", "auto"],
    ["-nauto"],
    ["-nlogical"],
    ["-n=2"],
    ["--numprocesses", "4"],
    ["--numprocesses=4"],
    ["--dist", "loadscope"],
    ["--dist=worksteal"],
    ["-q", "-p", "no:cacheprovider", "-n", "8", "--ignore=tests/test_deploy_test_path.py"],
    ["-o", "addopts=-n 2"],
    ["--override-ini=addopts=-n auto"],
])
def test_xdist_flag_detector_positive(args):
    assert gate._has_pytest_xdist_flags(args)


@pytest.mark.parametrize("args", [
    [],
    ["-q", "-p", "no:cacheprovider"],
    ["--no-header"],
    ["--noconftest"],
    ["-k", "test_numprocesses"],
    ["-k", "-n"],
    ["-m", "--dist"],
    ["-k-n2"],
    ["-o", "addopts=-q"],
    ["tests/test_n2.py"],
    ["-n2.py"],
    ["--", "-n", "2"],
    ["--", "--numprocesses=4"],
])
def test_xdist_flag_detector_negative(args):
    assert not gate._has_pytest_xdist_flags(args)


def test_gate_pytest_xdist_n2_counts_passed_and_respects_baseline(tmp_path: Path, monkeypatch):
    pytest.importorskip("xdist")
    (tmp_path / "test_two.py").write_text(
        "def test_a():\n    assert True\n\n\ndef test_b():\n    assert True\n"
    )

    def no_observer(*args, **kwargs):
        raise AssertionError("evidence.observe() must not run for a pytest-xdist gate")

    monkeypatch.setattr(evidence, "observe", no_observer)
    cmd = f"{sys.executable} -m pytest -q -p no:cacheprovider -n 2 test_two.py"

    res = gate.run_gate(tmp_path, cmd, runner="pytest")
    assert res.passed, res
    assert res.count == 2

    ok = gate.run_gate(tmp_path, cmd, baseline_count=2, runner="pytest")
    assert ok.passed, ok
    assert ok.count == 2
    assert ok.dropped == 0

    low = gate.run_gate(tmp_path, cmd, baseline_count=3, runner="pytest")
    assert not low.passed, low
    assert low.count == 2
    assert low.dropped == 1
    assert "2 passed, below the baseline of 3" in low.detail


def test_gate_plain_pytest_still_uses_observer(tmp_path: Path, monkeypatch):
    (tmp_path / "test_two.py").write_text(
        "def test_a():\n    assert True\n\n\ndef test_b():\n    assert True\n"
    )
    calls = []
    real = evidence.observe

    def spy(*args, **kwargs):
        calls.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(evidence, "observe", spy)
    res = gate.run_gate(tmp_path, f"{sys.executable} -m pytest -q -p no:cacheprovider test_two.py",
                        baseline_count=2, runner="pytest")
    assert res.passed, res
    assert res.count == 2
    assert len(calls) == 1
