"""LLM mutation testing is skipped when the candidate already fails its gate or patched tests."""
from __future__ import annotations

from conftest import BASE_CALC, FIXED_CALC, GOOD_TEST

MUT = [{"path": "calc.py", "old": "a + b", "new": "a * b"}]


def check_skipped(rc, report, fake_llm):
    assert rc == 1, report
    assert "VERDICT: WEAK" in report
    assert fake_llm.requests == [], "LLM was called although candidate checks failed"
    assert "LLM: skipped (candidate checks failed)" in report
    assert "unmodified control run did not pass" not in report
    assert "mutant m" not in report
    assert "no admissible mutant was run" not in report


def test_failing_gate_skips_llm_call(bugfix_repo, run_cli, fake_llm):
    repo, base, head = bugfix_repo
    fake_llm.mutants = MUT
    rc, _out, report = run_cli(repo, base, "--llm-url", fake_llm.url, "--llm-model", "fake",
                               "--gate-cmd", "exit 1", head=head)
    check_skipped(rc, report, fake_llm)
    assert "gate did not pass" in report


def test_failing_patched_tests_skip_llm_call(make_repo, run_cli, fake_llm):
    bad = "def add(a, b):\n    return a + b + 1\n"
    repo, base, head = make_repo({"calc.py": BASE_CALC}, {"calc.py": bad, "tests/test_calc.py": GOOD_TEST})
    fake_llm.mutants = MUT
    rc, _out, report = run_cli(repo, base, "--llm-url", fake_llm.url, "--llm-model", "fake", head=head)
    check_skipped(rc, report, fake_llm)


def test_red_first_not_applicable_skips_llm_call(make_repo, run_cli, fake_llm):
    repo, base, head = make_repo({"calc.py": FIXED_CALC}, {"tests/test_calc.py": GOOD_TEST})
    fake_llm.mutants = MUT
    rc, _out, report = run_cli(repo, base, "--llm-url", fake_llm.url, "--llm-model", "fake", head=head)
    check_skipped(rc, report, fake_llm)
    assert "red-first not applicable" in report


def test_passing_gate_and_red_first_still_calls_llm(bugfix_repo, run_cli, fake_llm):
    repo, base, head = bugfix_repo
    fake_llm.mutants = MUT
    rc, _out, report = run_cli(repo, base, "--llm-url", fake_llm.url, "--llm-model", "fake", head=head)
    assert rc == 0, report
    assert len(fake_llm.requests) >= 1
    assert "LLM: auto model fake" in report
    assert "Mutants: 1/1 killed" in report


def test_passing_candidate_with_tautological_tests_still_calls_llm(make_repo, run_cli, fake_llm):
    # red.green is True but red.red is False: the candidate itself passes, so mutants still run.
    test = "from calc import add\n\n\ndef test_add():\n    assert add(2, 2) in (0, 4)\n"
    repo, base, head = make_repo({"calc.py": BASE_CALC}, {"calc.py": FIXED_CALC, "tests/test_calc.py": test})
    fake_llm.mutants = MUT
    rc, _out, report = run_cli(repo, base, "--llm-url", fake_llm.url, "--llm-model", "fake", head=head)
    assert rc == 1, report
    assert len(fake_llm.requests) >= 1
    assert "LLM: skipped" not in report
    assert "tautological" in report


def test_skipped_gate_does_not_skip_llm(bugfix_repo, run_cli, fake_llm):
    repo, base, head = bugfix_repo
    fake_llm.mutants = MUT
    _rc, _out, report = run_cli(repo, base, "--llm-url", fake_llm.url, "--llm-model", "fake",
                                "--no-gate", head=head)
    assert len(fake_llm.requests) >= 1
    assert "LLM: skipped" not in report
