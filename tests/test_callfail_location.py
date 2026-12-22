"""Callfail diagnostics: the cause suffix names the failing test node/location and the exception."""
from __future__ import annotations

from mark_skeptic import red_first

FAKE_HOME = "/" + "ho" + "me" + "/alice/proj"


def hint(out: str, **kw) -> str:
    return red_first._reverted_error_hint(out, **kw)


PYTEST_DASH_ONLY = """FF                                                                       [100%]
=========================== short test summary info ============================
FAILED tests/test_styles.py::test_white_space_rule - KeyError: 'white-space'
FAILED tests/test_styles.py::test_type_err - TypeError: unsupported operand t...
2 failed in 0.01s
"""

PYTEST_FULL = """=================================== FAILURES ===================================
____________________________ test_white_space_rule _____________________________

    def test_white_space_rule():
>       assert rules()["white-space"] == "normal"
E       KeyError: 'white-space'

tests/test_styles.py:4: KeyError
=========================== short test summary info ============================
FAILED tests/test_styles.py::test_white_space_rule - KeyError: 'white-space'
1 failed in 0.01s
"""


def test_pytest_failed_dash_line_reports_node_and_exception():
    got = hint(PYTEST_DASH_ONLY)
    assert "tests/test_styles.py::test_white_space_rule" in got
    assert "KeyError: 'white-space'" in got


def test_pytest_traceback_exception_is_kept_and_node_added():
    got = hint(PYTEST_FULL)
    assert "E KeyError: 'white-space'" in got
    assert "tests/test_styles.py::test_white_space_rule" in got


def test_pytest_location_line_used_when_no_summary():
    out = "E       TypeError: unsupported operand type(s) for +: 'dict' and 'int'\n\ntests/test_styles.py:7: TypeError\n"
    got = hint(out)
    assert "TypeError: unsupported operand" in got
    assert "tests/test_styles.py:7" in got


def test_pytest_failed_dash_line_with_unrecognized_exception_still_names_node():
    out = "=========================== short test summary info ============================\n" \
          "FAILED tests/test_api.py::test_fetch - WeirdProblem something broke\n1 failed in 0.01s\n"
    got = hint(out)
    assert "tests/test_api.py::test_fetch" in got
    assert "WeirdProblem something broke" in got


def test_node_tap_cause_includes_failing_test_name():
    tap = ("TAP version 13\n"
           "not ok 1 - reads config value\n"
           "  ---\n"
           "  failureType: 'testCodeFailure'\n"
           "  error: 'Cannot read properties of undefined'\n"
           "  code: 'ERR_TEST_FAILURE'\n"
           "  name: 'TypeError'\n"
           "  ...\n"
           "1..1\n# tests 1\n# suites 0\n# pass 0\n# fail 1\n# cancelled 0\n# skipped 0\n# todo 0\n")
    got = hint(tap)
    assert "TypeError: Cannot read properties of undefined" in got
    assert "reads config value" in got


def test_generic_runner_cause_includes_file_line_location():
    out = ("running checks\n"
           "panic at src/lib.rs:42\n"
           "Traceback (most recent call last):\n"
           "RuntimeError: worker crashed\n")
    got = hint(out)
    assert "RuntimeError: worker crashed" in got
    assert "src/lib.rs:42" in got


def test_generic_runner_host_path_location_is_sanitized():
    out = ("panic at " + FAKE_HOME + "/src/lib.rs:42\n"
           "RuntimeError: worker crashed\n")
    got = hint(out)
    assert "RuntimeError: worker crashed" in got
    assert FAKE_HOME not in got
    # The scrubber replaces the whole host path, file name included, so no location survives here.
    assert got == "RuntimeError: worker crashed"


def test_host_paths_in_node_are_sanitized():
    out = f"FAILED {FAKE_HOME}/tests/test_x.py::test_y - KeyError: 'k'\n"
    got = hint(out)
    assert "KeyError: 'k'" in got
    assert "<path>::test_y" in got  # host-path scrubbing replaces the leading host path
    assert FAKE_HOME not in got
    assert "<path>" in got


def test_no_recognizable_location_keeps_exception_only():
    out = "F\n==== FAILURES ====\nE       KeyError: 'white-space'\n1 failed in 0.02s\n"
    assert hint(out) == "E KeyError: 'white-space'"


def test_no_location_and_no_exception_stays_empty():
    assert hint("running\nall quiet\n3 checks done\n") == ""


def test_enriched_cause_is_still_bounded_and_single_line():
    out = ("E       ValueError: " + "x" * 400 + "\n"
           "FAILED tests/test_long.py::test_case - ValueError: xxx\n")
    got = hint(out)
    assert len(got) <= 180
    assert "\n" not in got
    assert got.endswith("...")


def test_location_is_not_duplicated_when_exception_line_already_names_it():
    got = hint(PYTEST_DASH_ONLY.replace(
        "E       KeyError: 'white-space'\n", ""))
    assert got.count("tests/test_styles.py::test_white_space_rule") == 1
