"""Tests for Godot SceneTree CLI parsing, passing-test SCRIPT ERROR isolation, and compound Godot gates."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from mark_skeptic import gate, godot_observer


def test_scenetree_cli_pass_and_soft_assertion_fail() -> None:
    pass_out = (
        "Godot Engine v4.4.stable\n"
        "ok   test_math.gd:test_add\n"
        "ok   test_math.gd:test_sub\n"
        "2 tests, 0 failures\n"
    )
    rp = godot_observer.classify_godot_output(0, pass_out)
    assert rp.ok and rp.rc == 0 and rp.outcome == "pass" and len(rp.cases) == 2

    # Soft-assertion runner: 1 failing test with 3 failed checks reports "2 tests, 3 failures".
    fail_out = (
        "ok   test_math.gd:test_add\n"
        "  assertion failed in test_math.gd:test_sub: first\n"
        "  assertion failed in test_math.gd:test_sub: second\n"
        "  assertion failed in test_math.gd:test_sub: third\n"
        "FAIL test_math.gd:test_sub\n"
        "2 tests, 3 failures\n"
    )
    rf = godot_observer.classify_godot_output(1, fail_out)
    assert not rf.ok and rf.outcome == "assertion" and rf.cases == rp.cases


def test_scenetree_cli_production_and_callfail_script_errors() -> None:
    prod_err = (
        "SCRIPT ERROR: Invalid access to property or key 'total' on a base object of type 'Nil'.\n"
        "          at: _process (res://scripts/calc.gd:14)\n"
        "  script error in test_calc.gd:test_tick\n"
        "FAIL test_calc.gd:test_tick\n"
        "1 tests, 1 failures\n"
    )
    r_prod = godot_observer.classify_godot_output(1, prod_err, changed=("scripts/calc.gd",))
    assert r_prod.outcome == "production" and len(r_prod.cases) == 1

    test_err = (
        "SCRIPT ERROR: Invalid access to property or key 'total' on a base object of type 'Nil'.\n"
        "          at: test_tick (res://tests/test_calc.gd:14)\n"
        "  script error in test_calc.gd:test_tick\n"
        "FAIL test_calc.gd:test_tick\n"
        "1 tests, 1 failures\n"
    )
    r_call = godot_observer.classify_godot_output(1, test_err, changed=("scripts/calc.gd",))
    assert r_call.outcome == "callfail" and len(r_call.cases) == 1


def test_passing_test_script_error_does_not_poison_unrelated_assertion_failure() -> None:
    # A runner self-test intentionally triggers a Nil Nonexistent function SCRIPT ERROR and passes.
    # An unrelated test fails a real assertion; the run must classify as "assertion", not "incomplete".
    scenetree_out = (
        "ok   test_feature.gd:test_ok\n"
        "  assertion failed in test_feature.gd:test_quiet: unexpected log\n"
        "FAIL test_feature.gd:test_quiet\n"
        "SCRIPT ERROR: Invalid call. Nonexistent function 'missing_fn' in base 'Nil'.\n"
        "          at: Boom.explode (res://tests/test_runner_errors.gd:9)\n"
        "ok   test_runner_errors.gd:test_counts_script_error\n"
        "3 tests, 1 failures\n"
    )
    rs = godot_observer.classify_godot_output(1, scenetree_out, changed=("scripts/feature.gd",))
    assert rs.outcome == "assertion" and len(rs.cases) == 3

    gdunit_out = (
        "  res://tests/gdunit/test_feature.gd > test_quiet FAILED 2ms\n"
        "  Expecting: 'false' but is 'true'\n"
        "SCRIPT ERROR: Invalid call. Nonexistent function 'missing_fn' in base 'Nil'.\n"
        "          at: Boom.explode (res://tests/gdunit/test_runner_errors.gd:9)\n"
        "  res://tests/gdunit/test_runner_errors.gd > test_counts_script_error PASSED 2ms\n"
        "Overall Summary: 2 test cases | 0 errors | 1 failures | 0 flaky | 0 skipped | 0 orphans |\n"
    )
    rg = godot_observer.classify_godot_output(100, gdunit_out, changed=("scripts/feature.gd",))
    assert rg.outcome == "assertion" and len(rg.cases) == 2

    gut_out = (
        "/res://tests/gut/test_feature.gd\n"
        "* test_quiet\n"
        "    FAILED\n"
        "    expected true to be false\n"
        "/res://tests/gut/test_runner_errors.gd\n"
        "SCRIPT ERROR: Invalid call. Nonexistent function 'missing_fn' in base 'Nil'.\n"
        "          at: Boom.explode (res://tests/gut/test_runner_errors.gd:9)\n"
        "* test_counts_script_error\n"
        "    PASSED\n"
        "Tests:          2\n"
        "Passing Tests:  1\n"
        "Failing Tests:  1\n"
    )
    ru = godot_observer.classify_godot_output(1, gut_out, changed=("scripts/feature.gd",))
    assert ru.outcome == "assertion" and len(ru.cases) == 2


def test_passing_test_script_error_in_junit_xml_does_not_poison_failure(tmp_path: Path) -> None:
    py = sys.executable
    cmd = (
        f"{py} -c 'import pathlib, sys; "
        "p = pathlib.Path(\"reports/report_1/results.xml\"); "
        "p.parent.mkdir(parents=True, exist_ok=True); "
        "p.write_text("
        "\"<testsuite name=\\\"s\\\" tests=\\\"2\\\" failures=\\\"1\\\" errors=\\\"0\\\" skipped=\\\"0\\\">"
        "<testcase classname=\\\"res://tests/test_feature.gd\\\" name=\\\"test_quiet\\\">"
        "<failure message=\\\"assertion failed\\\">boom</failure></testcase>"
        "<testcase classname=\\\"res://tests/test_runner_errors.gd\\\" name=\\\"test_counts_script_error\\\"/>"
        "</testsuite>\"); "
        "print(\"SCRIPT ERROR: Invalid call. Nonexistent function \x27missing_fn\x27 in base \x27Nil\x27.\"); "
        "print(\"          at: Boom.explode (res://tests/test_runner_errors.gd:9)\"); "
        "sys.exit(1)'"
    )
    res = godot_observer.observe(tmp_path, cmd, timeout=30, changed=("scripts/feature.gd",))
    assert res.outcome == "assertion" and len(res.cases) == 2


@pytest.mark.parametrize("rc,out", [
    # Missing summary line (truncated/crashed mid-suite)
    (0, "ok   test_math.gd:test_add\n"),
    (1, "FAIL test_math.gd:test_add\n"),
    # Zero tests executed
    (0, "0 tests, 0 failures\n"),
    (1, "0 tests, 0 failures\n"),
    # Duplicate test case
    (0, "ok   test_math.gd:test_add\nok   test_math.gd:test_add\n2 tests, 0 failures\n"),
    # Summary total mismatch
    (0, "ok   test_math.gd:test_add\n2 tests, 0 failures\n"),
    (0, "ok   test_math.gd:test_add\nok   test_math.gd:test_sub\n1 tests, 0 failures\n"),
    # Duplicate summary lines
    (0, "ok   test_math.gd:test_add\n1 tests, 0 failures\n1 tests, 0 failures\n"),
    # Passing rc with FAIL case or nonzero summary failures
    (0, "FAIL test_math.gd:test_add\n1 tests, 1 failures\n"),
    (0, "ok   test_math.gd:test_add\n1 tests, 1 failures\n"),
    # Failing rc with zero failed cases or zero summary failures
    (1, "ok   test_math.gd:test_add\n1 tests, 0 failures\n"),
    (1, "FAIL test_math.gd:test_add\n1 tests, 0 failures\n"),
    # Runner load / discovery errors
    (1, "FAIL load test_broken.gd\nok   test_math.gd:test_add\n1 tests, 1 failures\n"),
    (1, "FAIL no test_ methods in test_empty.gd\nok   test_math.gd:test_add\n1 tests, 1 failures\n"),
    (1, "FAIL missing test file for TEST_FILTER: test_missing.gd\n0 tests, 1 failures\n"),
    # Parse error
    (1, "SCRIPT ERROR: Parse Error: Unexpected token\nFAIL test_math.gd:test_add\n1 tests, 1 failures\n"),
    # Nonexistent function in a FAILING test must stay incomplete (fail-closed)
    (1, (
        "SCRIPT ERROR: Invalid call. Nonexistent function 'new_api' in base 'Object'.\n"
        "          at: test_new (res://tests/test_feature.gd:10)\n"
        "  script error in test_feature.gd:test_new\n"
        "FAIL test_feature.gd:test_new\n"
        "1 tests, 1 failures\n"
    )),
    # Nonexistent function with NO location cannot be attributed to a passing test -> incomplete
    (1, (
        "SCRIPT ERROR: Invalid call. Nonexistent function 'missing_fn' in base 'Nil'.\n"
        "FAIL test_feature.gd:test_quiet\n"
        "ok   test_runner_errors.gd:test_ok\n"
        "2 tests, 1 failures\n"
    )),
    # Nonexistent function in an unexecuted helper file -> incomplete
    (1, (
        "SCRIPT ERROR: Invalid call. Nonexistent function 'missing_fn' in base 'Nil'.\n"
        "          at: helper (res://tests/helpers/stub.gd:5)\n"
        "FAIL test_feature.gd:test_quiet\n"
        "ok   test_runner_errors.gd:test_ok\n"
        "2 tests, 1 failures\n"
    )),
    # Nonexistent function in a test file that ALSO has a failing case -> incomplete
    (1, (
        "SCRIPT ERROR: Invalid call. Nonexistent function 'missing_fn' in base 'Nil'.\n"
        "          at: test_a (res://tests/test_mixed.gd:5)\n"
        "ok   test_mixed.gd:test_pass\n"
        "FAIL test_mixed.gd:test_fail\n"
        "2 tests, 1 failures\n"
    )),
])
def test_scenetree_cli_fail_closed_cases(rc: int, out: str) -> None:
    res = godot_observer.classify_godot_output(rc, out, changed=("scripts/feature.gd",))
    assert res.outcome == "incomplete", (rc, out, res)


def test_godot_compound_gate_splits_and_runs_trailing_checks(tmp_path: Path) -> None:
    py = sys.executable
    pass_gd = (
        f"{py} -c 'print(\"ok   test_math.gd:test_add\"); "
        "print(\"ok   test_math.gd:test_sub\"); "
        "print(\"2 tests, 0 failures\")'"
    )
    fail_gd = (
        f"{py} -c 'import sys; "
        "print(\"ok   test_math.gd:test_add\"); "
        "print(\"FAIL test_math.gd:test_sub\"); "
        "print(\"2 tests, 1 failures\"); sys.exit(1)'"
    )
    trailing_ok = f"{py} -c 'print(\"extra check ok\")'"
    trailing_fail = f"{py} -c 'import sys; print(\"FAILED tests/test_extra.py::test_boom\"); sys.exit(1)'"

    r_ok = gate.run_gate(tmp_path, f"{pass_gd} && {trailing_ok}", runner="godot", baseline_count=2)
    assert r_ok.passed and r_ok.count == 2, r_ok.detail

    r_low = gate.run_gate(tmp_path, f"{pass_gd} && {trailing_ok}", runner="godot", baseline_count=3)
    assert not r_low.passed and r_low.dropped == 1

    r_trail_fail = gate.run_gate(tmp_path, f"{pass_gd} && {trailing_fail}", runner="godot")
    assert not r_trail_fail.passed
    assert "chained after the tests" in r_trail_fail.detail
    assert "tests/test_extra.py::test_boom" in r_trail_fail.detail

    r_gd_fail = gate.run_gate(tmp_path, f"{fail_gd} && true", runner="godot")
    assert not r_gd_fail.passed
    assert "test_math.gd:test_sub" in r_gd_fail.detail


@pytest.mark.parametrize("sep", ["||", ";", "|", "&"])
def test_godot_gate_rejects_unsafe_shell_operators(tmp_path: Path, sep: str) -> None:
    res = gate.run_gate(
        tmp_path,
        f"godot --headless --path . -s tests/run_tests.gd {sep} true",
        runner="godot",
    )
    assert not res.passed
    assert "shell operators other than '&&'" in res.detail
