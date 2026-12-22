"""LLM mutation testing is skipped when red-first or the gate disqualifies the candidate."""
from __future__ import annotations

import pytest
from conftest import BASE_CALC, FIXED_CALC, GOOD_TEST

from mark_skeptic import gate, llm, mutants, red_first
from mark_skeptic.models import MutantSpec

LLM_ARGS = ("--llm-url", "http://localhost", "--llm-model", "fake")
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


def test_tautological_tests_skip_llm_call(make_repo, run_cli, fake_llm):
    test = "from calc import add\n\n\ndef test_add():\n    assert add(2, 2) in (0, 4)\n"
    repo, base, head = make_repo({"calc.py": BASE_CALC}, {"calc.py": FIXED_CALC, "tests/test_calc.py": test})
    fake_llm.mutants = MUT
    rc, _out, report = run_cli(repo, base, "--llm-url", fake_llm.url, "--llm-model", "fake", head=head)
    check_skipped(rc, report, fake_llm)
    assert "tautological" in report


def test_skipped_gate_does_not_skip_llm(bugfix_repo, run_cli, fake_llm):
    repo, base, head = bugfix_repo
    fake_llm.mutants = MUT
    _rc, _out, report = run_cli(repo, base, "--llm-url", fake_llm.url, "--llm-model", "fake",
                                "--no-gate", head=head)
    assert len(fake_llm.requests) >= 1
    assert "LLM: skipped" not in report


@pytest.fixture
def stages(monkeypatch):
    """Record the real CLI stage order, substituting only the remote proposal."""
    calls = []

    def track(module, name, fn):
        def record(*args, **kwargs):
            calls.append(name)
            return fn(*args, **kwargs)

        monkeypatch.setattr(module, name, record)

    track(red_first, "check", red_first.check)
    track(gate, "run_gate", gate.run_gate)
    track(llm, "propose_mutants", lambda *a, **kw: (MutantSpec("m1", **MUT[0]),))
    track(mutants, "run_mutants", mutants.run_mutants)
    return calls


@pytest.mark.parametrize(("body", "finding"), [
    ("assert add(2, 3) in (-1, 5)", "tautological"),
    ("if add(2, 3) != 5:\n        raise KeyError('wrong')", "reverted outcome callfail"),
    ("assert add(2, 3) == 6", "did not complete cleanly on the patched tree"),
], ids=["tautology", "callfail", "broken-patch"])
def test_red_first_failure_stops_before_gate_and_mutants(make_repo, run_cli, stages, body, finding):
    test = f"from calc import add\n\ndef test_add():\n    {body}\n"
    repo, base, head = make_repo({"calc.py": BASE_CALC}, {"calc.py": FIXED_CALC, "tests/test_calc.py": test})
    rc, out, report = run_cli(repo, base, *LLM_ARGS, head=head)
    assert stages == ["check"]
    assert rc == 1 and "VERDICT: WEAK" in report
    assert finding in report
    assert "full-suite gate skipped (red-first failed)" in out
    assert "full-suite gate skipped (red-first failed)" in report
    assert "Gate: skipped" in report and "--no-gate" not in report
    assert "LLM: skipped (candidate checks failed)" in report


def test_no_gate_still_requires_red_before_mutation(make_repo, run_cli, stages):
    test = "def test_constant():\n    assert True\n"
    repo, base, head = make_repo({"calc.py": BASE_CALC}, {"calc.py": FIXED_CALC, "tests/test_calc.py": test})
    rc, _, report = run_cli(repo, base, *LLM_ARGS, "--no-gate", head=head)
    assert stages == ["check"]
    assert rc == 1 and "tautological" in report
    assert "full-suite gate skipped (--no-gate)" in report
    assert "LLM: skipped (candidate checks failed)" in report


def test_pass_runs_gate_then_mutants_with_clean_builds(bugfix_repo, run_cli, stages):
    repo, base, head = bugfix_repo
    rc, _, report = run_cli(repo, base, *LLM_ARGS, "--build-cmd", "test ! -e built && touch built",
                            "--gate-cmd", "test -e built && echo damaged > calc.py", head=head)
    assert stages == ["check", "run_gate", "propose_mutants", "run_mutants"]
    assert rc == 0 and "Gate: PASS" in report
    assert "Mutants: 1/1 killed" in report


def test_gate_failure_stops_mutation(bugfix_repo, run_cli, stages):
    repo, base, head = bugfix_repo
    rc, _, report = run_cli(repo, base, *LLM_ARGS, "--gate-cmd", "exit 1", head=head)
    assert stages == ["check", "run_gate"]
    assert rc == 1 and "VERDICT: WEAK" in report and "Gate: FAIL" in report
    assert "LLM: skipped (candidate checks failed)" in report


@pytest.mark.parametrize("test_only", [True, False])
def test_inapplicable_red_first_still_runs_gate(make_repo, run_cli, stages, test_only):
    change = {"tests/test_calc.py": GOOD_TEST} if test_only else {"README.md": "docs"}
    repo, base, head = make_repo({"calc.py": FIXED_CALC}, change)
    rc, _, report = run_cli(repo, base, *LLM_ARGS, "--gate-cmd", "true", head=head)
    assert stages == (["check", "run_gate"] if test_only else ["run_gate"])
    assert rc == 1 and "red-first not applicable" in report and "Gate: PASS" in report


@pytest.mark.parametrize(("runner", "required"), [
    ("java", "--gate-cmd"), ("godot", "--gate-cmd"), ("unity", "--test-cmd"), ("ctest", "--test-cmd"),
])
def test_missing_runner_command_is_still_a_gate_error(bugfix_repo, run_cli, stages, runner, required):
    repo, base, head = bugfix_repo
    rc, _, report = run_cli(repo, base, *LLM_ARGS, "--runner", runner, head=head)
    assert stages == []
    assert rc == 1 and f"Gate: FAIL ({runner} runner needs {required}" in report


def test_unreal_requires_engine_before_checks(bugfix_repo, run_cli, stages):
    repo, base, head = bugfix_repo
    rc, _, report = run_cli(repo, base, *LLM_ARGS, "--runner", "unreal", "--test-cmd", "true", head=head)
    assert stages == []
    assert rc == 3 and "infrastructure: UnrealConfigError" in report


def test_failed_target_build_cannot_supply_red(bugfix_repo, run_cli, stages):
    repo, base, head = bugfix_repo
    rc, _, report = run_cli(repo, base, *LLM_ARGS, "--build-cmd", "exit 1", head=head)
    assert stages == ["check"]
    assert rc == 1 and "reverted outcome incomplete" in report
    assert "full-suite gate skipped (red-first failed)" in report
