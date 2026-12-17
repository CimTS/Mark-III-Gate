"""Unit checks: scope, test-path rules, mutant validation, gate parsing, verdict and report."""
from __future__ import annotations

from pathlib import Path

import pytest

from mark_skeptic import gate, mutants, report, scope, verdict
from mark_skeptic.evidence import split_pytest_cmd
from mark_skeptic.models import (
    EXIT_CODES,
    Evidence,
    GateResult,
    IdentityResult,
    LlmStatus,
    MutantResult,
    MutantSpec,
    RedFirstResult,
    Report,
    ScopeResult,
)


@pytest.mark.parametrize("path,is_test", [
    ("tests/test_a.py", True), ("pkg/tests/helpers.py", True), ("test_a.py", True), ("a_test.py", True),
    ("conftest.py", True), ("src/pkg/a.py", False), ("src/testing_utils.py", False), ("contest.py", False),
])
def test_is_test_path(path, is_test):
    assert scope.is_test_path(path) is is_test


def test_scope_check():
    assert scope.check(["a.py"]) == ScopeResult(False)
    assert scope.check(["a.py", "./b.py"], ["./a.py"]).stray == ("./b.py",)
    assert scope.check(["src/x/a.py", "docs/a.md"], [], ["src/*"]).stray == ("docs/a.md",)
    assert scope.check(["src/x/a.py"], ["other.py"], ["src/*"]).ok


@pytest.mark.parametrize("cmd,ok", [
    ("python3 -m pytest -q tests", True), ("python -m pytest", True), ("python3.12 -m pytest", True),
    ("/opt/venv/bin/python -m pytest -x", True), ("pytest -q", True), ("make test", False),
    ("python3 -m unittest", False), ("pythonista -m pytest", False),
])
def test_split_pytest_cmd(cmd, ok):
    assert (split_pytest_cmd(cmd) is not None) is ok


def test_passed_count():
    assert gate.passed_count("==== 12 passed, 1 skipped in 0.3s ====") == 12
    assert gate.passed_count("3 passed\n...\n7 passed in 1s") == 7
    assert gate.passed_count("no summary") is None


def test_mutant_validation(tmp_path):
    work = tmp_path
    (work / "m.py").write_text("def f(x):\n    return x + 1\n\n\ndef g(x):\n    return x + 1 if x else 0\n")
    prod = frozenset({"m.py"})

    def touched(_path):
        return frozenset({2})
    ok = MutantSpec("m1", "m.py", "return x + 1\n\n", "return x + 2\n\n")
    assert mutants.validate(ok, prod, work, touched) == ""
    assert "need exactly 1" in mutants.validate(MutantSpec("m", "m.py", "x + 1", "x"), prod, work, touched)
    assert "need exactly 1" in mutants.validate(MutantSpec("m", "m.py", "zzz", "x"), prod, work, touched)
    assert "does not touch" in mutants.validate(MutantSpec("m", "m.py", "else 0", "else 1"), prod, work, touched)
    assert "valid Python" in mutants.validate(MutantSpec("m", "m.py", "return x + 1\n\n", "return (\n\n"),
                                              prod, work, touched)
    for bad in ("../m.py", "/m.py", "tests/test_m.py", "other.py"):
        assert "production file" in mutants.validate(MutantSpec("m", bad, "x", "y"), prod | {bad}
                                                     if bad == "tests/test_m.py" else prod, work, touched)
    assert "oversized" in mutants.validate(MutantSpec("m", "m.py", "", "y"), prod, work, touched)
    assert mutants.is_trivial(MutantSpec("m", "m.py", "a+b", "a + b"))


@pytest.mark.parametrize("old,new,valid", [
    ("first = 1\nsecond = 2\nthird = 3", "first = 0\nsecond = 2\nthird = 3", False),
    ("first = 1\nsecond = 2\nthird = 3", "first = 1\nsecond = 2\nthird = 0", False),
    ("first = 1\nsecond = 2\nthird = 3", "first = 1\nsecond = 0\nthird = 3", True),
    ("second = 2", "second = 20", True),
    ("second = 2\n", "", True),
    ("second = 2", "second = 2\nsecond += 1", True),
    ("third = 3", "third = 30", False),
    ("second = 2\nthird = 3", "second = 20\nthird = 30", False),
    ("second = 2\nthird = 3", "second = 2\nthird = 3\nthird += 1", False),
])
def test_mutant_actual_changed_lines(tmp_path, old, new, valid):
    (tmp_path / "m.py").write_text("first = 1\nsecond = 2\nthird = 3\n")
    spec = MutantSpec("m1", "m.py", old, new)
    why = mutants.validate(spec, frozenset({"m.py"}), tmp_path, lambda _: frozenset({2}))
    assert (why == "") is valid, why


def _ev(**kw):
    base = {"identity": IdentityResult(True, "b" * 40, "h" * 40, "t" * 40, ("calc.py", "tests/test_calc.py")),
                "scope": ScopeResult(True), "gate": GateResult(True, True, 0, 3, "gate passed (3 passed)"),
                "red": RedFirstResult(True, True, True, "", "assertion", 1),
                "mutants": (MutantResult(MutantSpec("m1", "calc.py", "a + b", "a * b"), "killed"),),
                "llm": LlmStatus(True, "ollama", "model")}
    base.update(kw)
    return Evidence(**base)


def test_decide_real_and_weak_and_suspicious():
    assert verdict.decide(_ev())[0] == "REAL"
    assert verdict.decide(_ev(red=RedFirstResult(True, False, True, "taut", "pass", 1)))[0] == "WEAK"
    assert verdict.decide(_ev(gate=GateResult(True, False, 0, None, "gate failed (rc=1)")))[0] == "WEAK"
    assert verdict.decide(_ev(gate=GateResult(True, True, 2, 1, "x")))[0] == "WEAK"
    survived = (MutantResult(MutantSpec("m1", "calc.py", "a", "b"), "survived"),)
    assert verdict.decide(_ev(mutants=survived))[0] == "WEAK"
    assert verdict.decide(_ev(scope=ScopeResult(True, ("x",))))[0] == "SUSPICIOUS"
    assert verdict.decide(_ev(identity=IdentityResult(False, detail="tree")))[0] == "SUSPICIOUS"
    assert verdict.decide(_ev(identity=IdentityResult(False, detail="bad base", infra=True)))[0] == "ERROR"
    assert verdict.decide(_ev(error="preflight: full"))[0] == "ERROR"
    assert verdict.decide(_ev(llm=LlmStatus(False)))[0] == "SUSPICIOUS"
    assert verdict.decide(_ev(llm=LlmStatus(False), mutants=(), allow_deterministic_only=True))[0] == "REAL"
    # suspicious beats weak
    assert verdict.decide(_ev(scope=ScopeResult(True, ("x",)), mutants=survived))[0] == "SUSPICIOUS"


def test_exit_codes():
    assert EXIT_CODES == {"REAL": 0, "WEAK": 1, "SUSPICIOUS": 2, "ERROR": 3}


def test_report_is_deterministic_and_branded(tmp_path):
    ev = _ev()
    label, reasons, notes = verdict.decide(ev)
    r = Report(label, reasons, ev, notes)
    text = report.render(r)
    assert text == report.render(r)
    assert text.startswith("# Mark III verdict\n")
    assert "VERDICT: REAL" in text and "Mutants: 1/1 killed" in text
    assert report.report_name(r) == "mark-verdict-hhhhhhhh.md"
    path, digest = report.write_report(r, tmp_path / "r.md")
    import hashlib
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest
    assert not list(Path(tmp_path).glob("*.tmp"))
