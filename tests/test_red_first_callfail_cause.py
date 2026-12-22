"""Red-first callfail diagnostic tests: surface KeyError/IndexError/ValueError causes clearly."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from mark_skeptic import red_first


@pytest.mark.parametrize(
    "exc_line",
    [
        "E       KeyError: 'white-space'",
        "E       IndexError: list index out of range",
        "E       ValueError: invalid literal",
        "E       ZeroDivisionError: division by zero",
        "E       FileNotFoundError: missing.txt",
        "E       RuntimeError: unexpected state",
        "E       LookupError: unknown key",
    ],
)
def test_reverted_error_hint_extracts_python_callfail_exceptions(exc_line: str) -> None:
    sample = f"F\n==== FAILURES ====\n{exc_line}\n1 failed in 0.02s\n"
    expected = " ".join(exc_line.split())
    assert red_first._reverted_error_hint(sample) == expected


def test_reverted_error_hint_scrubs_host_paths_in_file_errors() -> None:
    sample = "E       FileNotFoundError: [Errno 2] No such file: '/tmp/secret-sandbox/a.txt'\n"
    hint = red_first._reverted_error_hint(sample)
    assert "FileNotFoundError:" in hint
    assert "/tmp/secret-sandbox" not in hint
    assert "<path>" in hint


def test_reverted_error_hint_ignores_plain_output_without_errors() -> None:
    assert red_first._reverted_error_hint("1 passed in 0.01s\n") == ""


def _init_repo(path: Path, base_files: dict[str, str], head_files: dict[str, str]) -> str:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    for rel, content in base_files.items():
        fp = path / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=path, check=True)
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=path, text=True).strip()
    for rel, content in head_files.items():
        fp = path / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "head"], cwd=path, check=True)
    return base


def test_red_first_callfail_reports_non_assertion_guidance_and_keyerror_cause(tmp_path: Path) -> None:
    repo = tmp_path / "repo_keyerror"
    base = _init_repo(
        repo,
        {"styles.py": "def rules():\n    return {'color': 'red'}\n"},
        {
            "styles.py": "def rules():\n    return {'color': 'red', 'white-space': 'normal'}\n",
            "tests/test_styles.py": (
                "from styles import rules\n\n"
                "def test_white_space_rule():\n"
                "    assert rules()['white-space'] == 'normal'\n"
            ),
        },
    )
    res = red_first.check(
        repo,
        base,
        ("styles.py", "tests/test_styles.py"),
        "python3 -m pytest -q tests/test_styles.py",
    )
    assert res.applicable is True
    assert res.red is False
    assert res.green is True
    assert res.reverted_outcome == "callfail"
    assert "lacks a verified behavioral failure" in res.detail
    assert "non-assertion exception" in res.detail
    assert "setup, import" not in res.detail
    assert "cause: E KeyError: 'white-space'" in res.detail


def test_red_first_incomplete_keeps_setup_import_message(tmp_path: Path) -> None:
    repo = tmp_path / "repo_import"
    base = _init_repo(
        repo,
        {"mod.py": "VALUE = 1\n"},
        {
            "mod.py": "VALUE = 1\nEXTRA = 2\n",
            "tests/test_mod.py": (
                "from mod import EXTRA\n\n"
                "def test_extra():\n"
                "    assert EXTRA == 2\n"
            ),
        },
    )
    res = red_first.check(
        repo,
        base,
        ("mod.py", "tests/test_mod.py"),
        "python3 -m pytest -q tests/test_mod.py",
    )
    assert res.applicable is True
    assert res.red is False
    assert res.green is True
    assert res.reverted_outcome == "incomplete"
    assert "lacks a verified behavioral failure" in res.detail
    assert "setup, import" in res.detail
    assert "non-assertion exception" not in res.detail
    assert "ImportError:" in res.detail


def test_red_first_out_of_file_helper_assertionerror_reports_assertion_cause(tmp_path: Path) -> None:
    repo = tmp_path / "repo_helper_assert"
    base = _init_repo(
        repo,
        {"calc.py": "def add(a, b):\n    return a - b\n"},
        {
            "calc.py": "def add(a, b):\n    return a + b\n",
            "tests/helpers.py": (
                "def assert_equal(got, want):\n"
                "    assert got == want\n"
            ),
            "tests/test_calc.py": (
                "from calc import add\n"
                "from tests.helpers import assert_equal\n\n"
                "def test_add():\n"
                "    assert_equal(add(2, 3), 5)\n"
            ),
        },
    )
    res = red_first.check(
        repo,
        base,
        ("calc.py", "tests/helpers.py", "tests/test_calc.py"),
        "python3 -m pytest -q tests/test_calc.py",
    )
    assert res.applicable is True
    assert res.red is False
    assert res.green is True
    assert res.reverted_outcome == "callfail"
    assert "lacks a verified behavioral failure" in res.detail
    assert "AssertionError" in res.detail
    assert "outside the accepted test/helper assertion path" in res.detail
    assert "tests/helpers.py:2" in res.detail
    assert "KeyError/AttributeError/IndexError" not in res.detail
    assert "non-assertion exception" not in res.detail


def test_red_first_callfail_typeerror_keeps_non_assertion_message(tmp_path: Path) -> None:
    repo = tmp_path / "repo_typeerror"
    base = _init_repo(
        repo,
        {"calc.py": "def val():\n    return None\n"},
        {
            "calc.py": "def val():\n    return 2\n",
            "tests/test_calc.py": (
                "from calc import val\n\n"
                "def test_val():\n"
                "    assert val() + 1 == 3\n"
            ),
        },
    )
    res = red_first.check(
        repo,
        base,
        ("calc.py", "tests/test_calc.py"),
        "python3 -m pytest -q tests/test_calc.py",
    )
    assert res.applicable is True
    assert res.red is False
    assert res.green is True
    assert res.reverted_outcome == "callfail"
    assert "non-assertion exception" in res.detail
    assert "KeyError/AttributeError/IndexError" in res.detail
    assert "TypeError:" in res.detail


def test_assertion_callfail_hint_handles_paths_bounds_and_primary_errors() -> None:
    hint_fn = getattr(red_first, "_assertion_callfail_hint", None)
    assert hint_fn is not None

    fake_path = "/" + "tmp" + "/secret-sandbox/tests/helpers.py"
    out = (
        "E       AssertionError: assert -1 == 5\n\n"
        f"{fake_path}:12: AssertionError\n"
        "FAILED tests/test_calc.py::test_add - AssertionError: assert -1 == 5\n"
    )
    hint = hint_fn(out)
    assert "AssertionError: assert -1 == 5" in hint
    assert "/tmp/secret-sandbox" not in hint
    assert "<path>:12" in hint
    assert "tests/test_calc.py::test_add" in hint

    # Primary non-assertion errors must not be misclassified as assertion callfail
    mixed = (
        "E       KeyError: 'k'\n"
        "E       AssertionError: bad\n"
        "tests/helpers.py:3: AssertionError\n"
    )
    assert hint_fn(mixed) == ""

    # Empty and plain output stay empty
    assert hint_fn("") == ""
    assert hint_fn("1 passed in 0.01s\n") == ""

    # No-summary output still surfaces file:line
    no_summary = "tests/helpers.py:9: AssertionError\n"
    got = hint_fn(no_summary)
    assert "AssertionError" in got
    assert "tests/helpers.py:9" in got

    # Summary-only output still surfaces test nodeid
    summary_only = "FAILED tests/test_calc.py::test_add - AssertionError: mismatch\n"
    got_summary = hint_fn(summary_only)
    assert "AssertionError: mismatch" in got_summary
    assert "tests/test_calc.py::test_add" in got_summary

    # Bounded to limit and single-line
    long_out = f"E       AssertionError: {'x' * 300}\ntests/helpers.py:4: AssertionError\n"
    bounded = hint_fn(long_out, limit=120)
    assert len(bounded) <= 120
    assert "\n" not in bounded
    assert bounded.endswith("...")


def test_red_first_generic_crash_signal_callfail_reports_fatal_signal_message(tmp_path: Path) -> None:
    repo = tmp_path / "repo_sigsegv"
    base = _init_repo(
        repo,
        {"impl.txt": "crash\n"},
        {
            "impl.txt": "ok\n",
            "tests/run.py": (
                "import os, pathlib, signal\n"
                "if pathlib.Path('impl.txt').read_text().strip() == 'crash':\n"
                "    os.kill(os.getpid(), signal.SIGSEGV)\n"
            ),
        },
    )
    res = red_first.check(
        repo,
        base,
        ("impl.txt", "tests/run.py"),
        f"{sys.executable} tests/run.py",
        runner="generic",
        build_cmd="true",
    )
    assert res.applicable is True
    assert res.red is False
    assert res.green is True
    assert res.reverted_outcome == "callfail"
    assert "lacks a verified behavioral failure" in res.detail
    assert "fatal signal" in res.detail
    assert "SIGSEGV" in res.detail
    assert "KeyError/AttributeError/IndexError" not in res.detail
    assert ".get()" not in res.detail
