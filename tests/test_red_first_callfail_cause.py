"""Red-first callfail diagnostic tests: surface KeyError/IndexError/ValueError causes clearly."""
from __future__ import annotations

import subprocess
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
