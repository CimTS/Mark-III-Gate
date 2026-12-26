"""Mutant kills when a sibling changed production file raises on the mutated return value."""
from __future__ import annotations

BASE_RULES = """def allow(value: int) -> bool:
    return value == 1
"""

HEAD_RULES = """def allow(value: int) -> bool:
    return value == 1 or value == 2
"""

BASE_CALLER = """from rules import allow


def enforce(value: int) -> str:
    if not allow(value):
        raise ValueError("denied")
    return "legacy"
"""

HEAD_CALLER = """from rules import allow


def enforce(value: int) -> str:
    if not allow(value):
        raise ValueError("denied")
    return "allowed"
"""

TEST_CALLER = """import pytest

from caller import enforce


def test_enforce_allows_valid_values_and_rejects_other() -> None:
    assert enforce(1) == "allowed"
    assert enforce(2) == "allowed"
    with pytest.raises(ValueError):
        enforce(3)
"""


def test_mutant_in_helper_module_caught_by_sibling_changed_caller(
    make_repo, run_cli, fake_llm
) -> None:
    repo, base, head = make_repo(
        {"rules.py": BASE_RULES, "caller.py": BASE_CALLER},
        {
            "rules.py": HEAD_RULES,
            "caller.py": HEAD_CALLER,
            "tests/test_caller.py": TEST_CALLER,
        },
    )
    fake_llm.mutants = [
        {
            "path": "rules.py",
            "old": "return value == 1 or value == 2",
            "new": "return value == 1 and value == 2",
        }
    ]
    rc, _out, report = run_cli(
        repo, base, "--llm-url", fake_llm.url, "--llm-model", "fake", head=head
    )
    assert rc == 0, report
    assert "VERDICT: REAL" in report
    assert "Mutants: 1/1 killed" in report
    assert "no completed behavioral failure" not in report


def test_mutant_in_helper_causing_setup_error_via_sibling_remains_error(
    make_repo, run_cli, fake_llm
) -> None:
    setup_test = """import pytest

from caller import enforce


@pytest.fixture
def checked() -> str:
    return enforce(2)


def test_enforce_via_fixture(checked: str) -> None:
    assert checked == "allowed"
    with pytest.raises(ValueError):
        enforce(3)
"""
    repo, base, head = make_repo(
        {"rules.py": "def allow(value: int) -> bool:\n    return value in (1, 2)\n", "caller.py": BASE_CALLER},
        {
            "rules.py": HEAD_RULES,
            "caller.py": HEAD_CALLER,
            "tests/test_caller.py": setup_test,
        },
    )
    fake_llm.mutants = [
        {
            "path": "rules.py",
            "old": "return value == 1 or value == 2",
            "new": "return value == 1 and value == 2",
        }
    ]
    rc, _out, report = run_cli(
        repo, base, "--llm-url", fake_llm.url, "--llm-model", "fake", head=head
    )
    assert rc == 1, report
    assert "mutant m1 error" in report
    assert "no completed behavioral failure" in report
    assert "Mutants: 0/1 killed" in report


def test_mutant_in_helper_causing_error_in_unchanged_caller_remains_error(
    make_repo,
) -> None:
    from mark_skeptic.mutants import MutantSpec, run_mutants

    repo, base, _head = make_repo(
        {"rules.py": BASE_RULES, "caller.py": HEAD_CALLER},
        {
            "rules.py": HEAD_RULES,
            "caller.py": HEAD_CALLER,
            "tests/test_caller.py": TEST_CALLER,
        },
    )
    spec = MutantSpec(
        id="m1",
        path="rules.py",
        old="return value == 1 or value == 2",
        new="return value == 1 and value == 2",
    )
    results = run_mutants(
        [spec],
        ("rules.py", "tests/test_caller.py"),
        repo,
        repo.parent / "scratch-unchanged",
        "python3 -m pytest -q -p no:cacheprovider tests/test_caller.py",
        base,
        mutant_workers=1,
    )
    assert len(results) == 1
    assert results[0].status == "error"
    assert "no completed behavioral failure" in results[0].detail
