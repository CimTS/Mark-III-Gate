"""Tests for the --test-only verification lane and test sidecar classification."""
from __future__ import annotations

import shutil

import pytest
from conftest import FIXED_CALC, GOOD_TEST

from mark_skeptic import cli, gate, llm, scope, verdict
from mark_skeptic.models import Evidence, GateResult, IdentityResult, LlmStatus, RedFirstResult, ScopeResult

BROKEN_TEST = (
    "from calc import add\n\n\n"
    "def test_add():\n"
    "    assert add(2, 3) == 999\n"
)


def _require_test_only_flag():
    assert "--test-only" in cli.build_parser().format_help()


def test_parser_exposes_test_only_flag():
    _require_test_only_flag()
    args = cli.build_parser().parse_args(["--base", "main", "--test-only"])
    assert args.test_only is True
    default_args = cli.build_parser().parse_args(["--base", "main"])
    assert default_args.test_only is False


def test_default_without_test_only_stays_weak_while_opt_in_is_real(make_repo, run_cli, fake_llm):
    _require_test_only_flag()
    repo, base, head = make_repo(
        {"calc.py": FIXED_CALC, "tests/test_calc.py": BROKEN_TEST},
        {"tests/test_calc.py": GOOD_TEST},
    )
    rc_default, _, rep_default = run_cli(
        repo, base, "--llm-url", fake_llm.url, "--llm-model", "fake", head=head
    )
    assert rc_default == 1, rep_default
    assert "VERDICT: WEAK" in rep_default
    assert "no production file in the patch" in rep_default

    rc_opt, _, rep_opt = run_cli(
        repo, base, "--test-only", "--llm-url", fake_llm.url, "--llm-model", "fake", head=head
    )
    assert rc_opt == 0, rep_opt
    assert "VERDICT: REAL" in rep_opt
    assert "Mode: test-only" in rep_opt
    assert "LLM: skipped (test-only mode)" in rep_opt
    assert "Red-first (test-only): base outcome assertion; head run passed" in rep_opt
    assert "Gate: PASS" in rep_opt
    assert fake_llm.requests == []


def test_test_only_without_llm_args_still_real(make_repo, run_cli):
    _require_test_only_flag()
    repo, base, head = make_repo(
        {"calc.py": FIXED_CALC, "tests/test_calc.py": BROKEN_TEST},
        {"tests/test_calc.py": GOOD_TEST},
    )
    rc, _, report = run_cli(repo, base, "--test-only", head=head)
    assert rc == 0, report
    assert "VERDICT: REAL" in report
    assert "Mode: test-only" in report
    assert "LLM: skipped (test-only mode)" in report
    assert "no mutation review" not in report


def test_test_only_deletes_orphan_sidecar_and_adds_regression_test(make_repo, run_cli):
    _require_test_only_flag()
    check_test = (
        "from pathlib import Path\n\n\n"
        "def test_no_orphan_uid():\n"
        "    assert not Path('tests/test_orphan.gd.uid').exists()\n"
    )
    repo, base, head = make_repo(
        {"calc.py": FIXED_CALC, "tests/test_orphan.gd.uid": "uid://orphan\n"},
        {"tests/test_orphan.gd.uid": None, "tests/test_no_orphan_uid.py": check_test},
    )
    rc, _, report = run_cli(repo, base, "--test-only", head=head)
    assert rc == 0, report
    assert "VERDICT: REAL" in report
    assert "Red-first (test-only): base outcome assertion; head run passed (1 case(s))" in report
    assert "Gate: PASS" in report


def test_test_only_fixes_godot_test_fixture_and_adds_python_regression(make_repo, run_cli):
    _require_test_only_flag()
    check_test = (
        "from pathlib import Path\n\n\n"
        "def test_fixture_clean():\n"
        "    text = Path('gdunit4/test_hookup.gd').read_text()\n"
        "    assert 'BROKEN_REF' not in text\n"
    )
    repo, base, head = make_repo(
        {"scripts/game.gd": "extends Node\n", "gdunit4/test_hookup.gd": "var x = BROKEN_REF\n"},
        {"gdunit4/test_hookup.gd": "var x = 1\n", "tests/test_hookup_clean.py": check_test},
    )
    rc, _, report = run_cli(repo, base, "--test-only", head=head)
    assert rc == 0, report
    assert "VERDICT: REAL" in report
    assert "Gate: PASS" in report


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_test_only_node_deletes_sidecar_and_adds_mjs_test(make_repo, run_cli):
    _require_test_only_flag()
    mjs = (
        "import test from 'node:test';\n"
        "import assert from 'node:assert/strict';\n"
        "import fs from 'node:fs';\n"
        "test('no orphan uid', () => {\n"
        "  assert.equal(fs.existsSync('tests/test_orphan.gd.uid'), false);\n"
        "});\n"
    )
    repo, base, head = make_repo(
        {"app.mjs": "export const x = 1;\n", "tests/test_orphan.gd.uid": "uid://orphan\n"},
        {"tests/test_orphan.gd.uid": None, "tests/orphan.test.mjs": mjs},
    )
    rc, _, report = run_cli(repo, base, "--test-only", head=head)
    assert rc == 0, report
    assert "VERDICT: REAL" in report
    assert "Red-first (test-only): base outcome assertion; head run passed (1 case(s))" in report
    assert "Gate: PASS" in report


def test_test_only_rejects_production_file_as_suspicious(make_repo, run_cli, fake_llm, monkeypatch):
    _require_test_only_flag()
    called = []
    monkeypatch.setattr(gate, "run_gate", lambda *a, **kw: called.append("gate"))
    monkeypatch.setattr(llm, "propose_mutants", lambda *a, **kw: called.append("llm"))
    repo, base, head = make_repo(
        {"calc.py": "def add(a, b):\n    return a - b\n", "tests/test_calc.py": BROKEN_TEST},
        {"calc.py": FIXED_CALC, "tests/test_calc.py": GOOD_TEST},
    )
    rc, _, report = run_cli(
        repo, base, "--test-only", "--llm-url", fake_llm.url, "--llm-model", "fake", head=head
    )
    assert rc == 2, report
    assert "VERDICT: SUSPICIOUS" in report
    assert "--test-only requires a test-only diff" in report
    assert "calc.py" in report
    assert called == []
    assert fake_llm.requests == []


def test_test_only_rejects_docs_plus_test_as_suspicious(make_repo, run_cli):
    _require_test_only_flag()
    repo, base, head = make_repo(
        {"calc.py": FIXED_CALC, "README.md": "old\n", "tests/test_calc.py": BROKEN_TEST},
        {"README.md": "new\n", "tests/test_calc.py": GOOD_TEST},
    )
    rc, _, report = run_cli(repo, base, "--test-only", head=head)
    assert rc == 2, report
    assert "VERDICT: SUSPICIOUS" in report
    assert "README.md" in report


def test_test_only_rejects_tautological_already_passing_base(make_repo, run_cli):
    _require_test_only_flag()
    extra_taut = GOOD_TEST + "\ndef test_extra():\n    assert True\n"
    repo, base, head = make_repo(
        {"calc.py": FIXED_CALC, "tests/test_calc.py": GOOD_TEST},
        {"tests/test_calc.py": extra_taut},
    )
    rc, _, report = run_cli(repo, base, "--test-only", head=head)
    assert rc == 1, report
    assert "VERDICT: WEAK" in report
    assert "tautological" in report
    assert "Gate: skipped" in report


def test_test_only_rejects_added_only_tautological_test(make_repo, run_cli):
    _require_test_only_flag()
    taut_new = "def test_taut():\n    assert True\n"
    repo, base, head = make_repo(
        {"calc.py": FIXED_CALC},
        {"tests/test_calc.py": taut_new},
    )
    rc, _, report = run_cli(repo, base, "--test-only", head=head)
    assert rc == 1, report
    assert "VERDICT: WEAK" in report
    assert "tautological" in report


def test_test_only_rejects_dropped_failing_test_case(make_repo, run_cli):
    _require_test_only_flag()
    base_test = (
        "from calc import add\n\n\n"
        "def test_ok():\n"
        "    assert add(1, 1) == 2\n\n\n"
        "def test_broken():\n"
        "    assert add(2, 3) == 999\n"
    )
    dropped_test = (
        "from calc import add\n\n\n"
        "def test_ok():\n"
        "    assert add(1, 1) == 2\n"
    )
    repo, base, head = make_repo(
        {"calc.py": FIXED_CALC, "tests/test_calc.py": base_test},
        {"tests/test_calc.py": dropped_test},
    )
    rc, _, report = run_cli(repo, base, "--test-only", head=head)
    assert rc == 1, report
    assert "VERDICT: WEAK" in report
    assert "dropped or renamed" in report


def test_test_only_allows_adding_extra_case_while_fixing_existing(make_repo, run_cli):
    _require_test_only_flag()
    fixed_plus = GOOD_TEST + "\ndef test_zero():\n    assert add(0, 0) == 0\n"
    repo, base, head = make_repo(
        {"calc.py": FIXED_CALC, "tests/test_calc.py": BROKEN_TEST},
        {"tests/test_calc.py": fixed_plus},
    )
    rc, _, report = run_cli(repo, base, "--test-only", head=head)
    assert rc == 0, report
    assert "VERDICT: REAL" in report
    assert "(2 case(s))" in report


def test_test_only_accepts_existing_test_callfail_on_base(make_repo, run_cli):
    _require_test_only_flag()
    callfail_base = (
        "from pathlib import Path\n\n\n"
        "def test_reads_fixture():\n"
        "    text = Path('tests/missing_fixture.txt').read_text()\n"
        "    assert 'ok' in text\n"
    )
    fixed_head = (
        "from pathlib import Path\n\n\n"
        "def test_reads_fixture():\n"
        "    text = Path('tests/fixture.txt').read_text()\n"
        "    assert 'ok' in text\n"
    )
    repo, base, head = make_repo(
        {"calc.py": FIXED_CALC, "tests/fixture.txt": "ok\n", "tests/test_fix.py": callfail_base},
        {"tests/test_fix.py": fixed_head},
    )
    rc, _, report = run_cli(repo, base, "--test-only", head=head)
    assert rc == 0, report
    assert "VERDICT: REAL" in report
    assert "base outcome callfail" in report


def test_test_only_rejects_new_test_callfail_on_base(make_repo, run_cli):
    _require_test_only_flag()
    bad_new_test = (
        "from pathlib import Path\n\n\n"
        "def test_orphan_bad():\n"
        "    if Path('tests/test_orphan.gd.uid').exists():\n"
        "        raise KeyError('boom')\n"
        "    assert True\n"
    )
    repo, base, head = make_repo(
        {"calc.py": FIXED_CALC, "tests/test_orphan.gd.uid": "uid://orphan\n"},
        {"tests/test_orphan.gd.uid": None, "tests/test_orphan_bad.py": bad_new_test},
    )
    rc, _, report = run_cli(repo, base, "--test-only", head=head)
    assert rc == 1, report
    assert "VERDICT: WEAK" in report
    assert "non-assertion exception" in report


def test_test_only_fails_when_gate_fails(make_repo, run_cli):
    _require_test_only_flag()
    repo, base, head = make_repo(
        {"calc.py": FIXED_CALC, "tests/test_calc.py": BROKEN_TEST},
        {"tests/test_calc.py": GOOD_TEST},
    )
    rc, _, report = run_cli(repo, base, "--test-only", "--gate-cmd", "exit 1", head=head)
    assert rc == 1, report
    assert "VERDICT: WEAK" in report
    assert "Gate: FAIL" in report


def test_test_only_fails_when_head_test_fails(make_repo, run_cli):
    _require_test_only_flag()
    still_broken = (
        "from calc import add\n\n\n"
        "def test_add():\n"
        "    assert add(2, 3) == 888\n"
    )
    repo, base, head = make_repo(
        {"calc.py": FIXED_CALC, "tests/test_calc.py": BROKEN_TEST},
        {"tests/test_calc.py": still_broken},
    )
    rc, _, report = run_cli(repo, base, "--test-only", head=head)
    assert rc == 1, report
    assert "VERDICT: WEAK" in report
    assert "did not complete cleanly on the patched tree" in report


@pytest.mark.parametrize("path,want_lang", [
    ("gdunit4/combat_suite.gd.uid", True),
    ("gdunit/test_art.gd.uid", True),
    ("gut/inventory_suite.gd.uid", True),
    ("tests/test_save_store.gd.uid", True),
    ("scripts/player.gd.uid", False),
    ("addons/gut/test_gut.gd.uid", False),
    ("Assets/EditMode/Helper.cs.meta", True),
    ("Assets/PlayMode/Bootstrap.cs.meta", True),
    ("Assets/Scripts/PlayerController.cs.meta", False),
])
def test_scope_sidecar_classification(path, want_lang):
    assert scope.is_language_test_path(path) is want_lang
    assert scope.is_godot_test_path(path) is False
    assert scope.is_unity_test_path(path) is False


def test_verdict_decide_test_only_evidence_unit():
    assert hasattr(Evidence, "test_only") or "test_only" in Evidence.__dataclass_fields__
    ident = IdentityResult(True, "a" * 40, "b" * 40, "c" * 40, ("tests/test_a.py",))
    ev_real = Evidence(
        ident,
        ScopeResult(True),
        GateResult(True, True, 0, 5, "gate passed (5 passed)"),
        RedFirstResult(True, True, True, "", "assertion", 1),
        (),
        LlmStatus(False, skipped="test-only mode"),
        test_only=True,
    )
    label, reasons, notes = verdict.decide(ev_real)
    assert label == "REAL"
    assert reasons == ()
    assert any("test-only mode" in n for n in notes)

    ev_susp = Evidence(
        ident,
        ScopeResult(True),
        llm=LlmStatus(False, skipped="test-only scope violation"),
        test_only=True,
        non_test_files=("calc.py",),
    )
    label_s, reasons_s, _ = verdict.decide(ev_susp)
    assert label_s == "SUSPICIOUS"
    assert any("calc.py" in r for r in reasons_s)

    # Standard mode (test_only=False) still requires admissible mutants when LLM is requested
    ev_std_no_mutants = Evidence(
        ident,
        ScopeResult(True),
        GateResult(True, True, 0, 5, "gate passed (5 passed)"),
        RedFirstResult(True, True, True, "", "assertion", 1),
        (),
        LlmStatus(True, "ollama", "fake"),
        test_only=False,
    )
    label_std, reasons_std, _ = verdict.decide(ev_std_no_mutants)
    assert label_std == "WEAK"
    assert any("no admissible mutant was run" in r for r in reasons_std)

    # Test-only mode never requires mutants even when llm.requested=True and skipped=""
    ev_to_llm = Evidence(
        ident,
        ScopeResult(True),
        GateResult(True, True, 0, 5, "gate passed (5 passed)"),
        RedFirstResult(True, True, True, "", "assertion", 1),
        (),
        LlmStatus(True, "ollama", "fake"),
        test_only=True,
    )
    label_to, reasons_to, _ = verdict.decide(ev_to_llm)
    assert label_to == "REAL"
    assert reasons_to == ()
