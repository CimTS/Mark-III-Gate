"""Strict case-record classification: only verified assertions or changed-production exceptions count."""
from __future__ import annotations

import hashlib
import json

import pytest
from conftest import BASE_CALC, FIXED_CALC

from mark_skeptic.evidence import _classify
from mark_skeptic.proc import Proc

CASE = hashlib.sha256(b"tests/test_a.py::test_a").hexdigest()
PROD = "pkg/a.py"
PROD_HASH = hashlib.sha256(PROD.encode()).hexdigest()
OTHER_HASH = hashlib.sha256(b"tests/test_a.py").hexdigest()


def record(rc, call, *, problems=(), setup="pass", teardown="pass", steps=None):
    rows = {CASE: steps if steps is not None else [["setup", setup], ["call", call], ["teardown", teardown]]}
    return Proc(rc, ""), json.dumps([rc, list(problems), rows]).encode()


def classify(rc, call, **kw):
    proc, raw = record(rc, call, **kw)
    return _classify(proc, raw, (PROD,))


def test_pass_and_verified_failures():
    assert classify(0, "pass").outcome == "pass" and classify(0, "pass").ok
    assert classify(1, "assertion").outcome == "assertion"
    assert classify(1, PROD_HASH).outcome == "production"


@pytest.mark.parametrize("kw", [
    {"setup": "error"}, {"teardown": "error"}, {"setup": "skipped"},
    {"problems": ["collection"]}, {"problems": ["deselected"]},
    {"steps": [["setup", "pass"], ["teardown", "pass"]]},
])
def test_setup_teardown_and_collection_problems_are_incomplete(kw):
    assert classify(1, "assertion", **kw).outcome == "incomplete"


def test_unattributed_or_test_file_exception_is_incomplete():
    assert classify(1, OTHER_HASH).outcome == "incomplete"
    assert classify(1, "error").outcome == "incomplete"
    assert classify(1, "skipped").outcome == "incomplete"


def test_rc_must_agree_with_rows():
    assert classify(0, "assertion").outcome == "incomplete"
    assert classify(1, "pass").outcome == "incomplete"
    _proc, raw = record(1, "assertion")
    assert _classify(Proc(2, ""), raw, (PROD,)).outcome == "incomplete"
    assert _classify(Proc(0, ""), b"", (PROD,)).outcome == "incomplete"


def test_explicit_assertionerror_raise_is_not_an_assert_statement(make_repo, run_cli):
    test = ("from calc import add\n\n\ndef test_add():\n    if add(2, 3) != 5:\n"
            "        raise AssertionError('wrong')\n")
    repo, base, head = make_repo({"calc.py": BASE_CALC}, {"calc.py": FIXED_CALC, "tests/test_calc.py": test})
    rc, out, report = run_cli(repo, base, "--no-llm", "--allow-deterministic-only", head=head)
    assert rc == 1, out
    assert "lacks a verified behavioral failure" in report


def test_pytest_raises_did_not_raise_counts_as_assertion(make_repo, run_cli):
    base_src = "def parse(s):\n    return int(s or 0)\n"
    fixed = "def parse(s):\n    if not s:\n        raise ValueError('empty')\n    return int(s)\n"
    test = ("import pytest\nfrom p import parse\n\n\ndef test_empty():\n"
            "    with pytest.raises(ValueError):\n        parse('')\n")
    repo, base, head = make_repo({"p.py": base_src}, {"p.py": fixed, "tests/test_p.py": test})
    rc, out, report = run_cli(repo, base, "--no-llm", "--allow-deterministic-only", head=head)
    assert rc == 0, out
    assert "reverted outcome assertion" in report



def test_forged_did_not_raise_inside_other_with_block_is_rejected(make_repo, run_cli):
    base_src = "def parse(s):\n    return int(s or 0)\n"
    fixed = "def parse(s):\n    if not s:\n        raise ValueError('empty')\n    return int(s)\n"
    test = ("import pytest\nfrom p import parse\n\n\ndef test_empty(tmp_path):\n"
            "    f = tmp_path / 'x.txt'\n    f.write_text('x')\n"
            "    with open(f) as fh: pytest.fail('DID NOT RAISE ValueError')\n")
    repo, base, head = make_repo({"p.py": base_src}, {"p.py": fixed, "tests/test_p.py": test})
    rc, out, report = run_cli(repo, base, "--no-llm", "--allow-deterministic-only", head=head)
    assert rc == 1, out
    assert "lacks a verified behavioral failure" in report
    assert "reverted outcome assertion" not in report


def test_bare_pytest_fail_did_not_raise_is_rejected(make_repo, run_cli):
    base_src = "def parse(s):\n    return int(s or 0)\n"
    fixed = "def parse(s):\n    if not s:\n        raise ValueError('empty')\n    return int(s)\n"
    test = ("import pytest\nfrom p import parse\n\n\ndef test_empty():\n"
            "    parse('')\n    pytest.fail('DID NOT RAISE ValueError')\n")
    repo, base, head = make_repo({"p.py": base_src}, {"p.py": fixed, "tests/test_p.py": test})
    rc, out, report = run_cli(repo, base, "--no-llm", "--allow-deterministic-only", head=head)
    assert rc == 1, out
    assert "lacks a verified behavioral failure" in report


def test_same_file_helper_with_real_assert_passes_red_first(make_repo, run_cli):
    test = (
        "from calc import add\n\n\n"
        "def _assert_sum(got, want):\n"
        "    assert got == want, f'expected {want}, got {got}'\n\n\n"
        "def test_add():\n"
        "    _assert_sum(add(2, 3), 5)\n"
    )
    repo, base, head = make_repo({"calc.py": BASE_CALC}, {"calc.py": FIXED_CALC, "tests/test_calc.py": test})
    rc, out, report = run_cli(repo, base, "--no-llm", "--allow-deterministic-only", head=head)
    assert rc == 0, out
    assert "reverted outcome assertion" in report


def test_same_file_helper_with_explicit_raise_assertionerror_is_rejected(make_repo, run_cli):
    test = (
        "from calc import add\n\n\n"
        "def _assert_sum(got, want):\n"
        "    if got != want:\n"
        "        raise AssertionError('wrong')\n\n\n"
        "def test_add():\n"
        "    _assert_sum(add(2, 3), 5)\n"
    )
    repo, base, head = make_repo({"calc.py": BASE_CALC}, {"calc.py": FIXED_CALC, "tests/test_calc.py": test})
    rc, out, report = run_cli(repo, base, "--no-llm", "--allow-deterministic-only", head=head)
    assert rc == 1, out
    assert "lacks a verified behavioral failure" in report
    assert "reverted outcome assertion" not in report


def test_same_file_helper_called_through_production_is_not_credited_as_assertion(make_repo, run_cli):
    base_src = "def run_check(cb):\n    return cb(-1)\n"
    fixed_src = "def run_check(cb):\n    return cb(5)\n"
    test = (
        "from calc import run_check\n\n\n"
        "def _check(val):\n"
        "    assert val == 5\n\n\n"
        "def test_callback():\n"
        "    run_check(_check)\n"
    )
    repo, base, head = make_repo({"calc.py": base_src}, {"calc.py": fixed_src, "tests/test_calc.py": test})
    rc, out, report = run_cli(repo, base, "--no-llm", "--allow-deterministic-only", head=head)
    assert rc == 1, out
    assert "lacks a verified behavioral failure" in report
    assert "reverted outcome assertion" not in report


def test_unittest_assert_equal_passes_red_first(make_repo, run_cli):
    test = (
        "import unittest\n"
        "from calc import add\n\n\n"
        "class TestCalc(unittest.TestCase):\n"
        "    def test_add(self):\n"
        "        self.assertEqual(add(2, 3), 5)\n"
    )
    repo, base, head = make_repo({"calc.py": BASE_CALC}, {"calc.py": FIXED_CALC, "tests/test_calc.py": test})
    rc, out, report = run_cli(repo, base, "--no-llm", "--allow-deterministic-only", head=head)
    assert rc == 0, out
    assert "reverted outcome assertion" in report


@pytest.mark.parametrize("check_line", [
    "self.assertIn(5, [add(2, 3)])",
    "self.assertTrue(add(2, 3) == 5)",
    "self.assertFalse(add(2, 3) != 5)",
])
def test_unittest_assert_in_and_true_pass_red_first(make_repo, run_cli, check_line):
    test = (
        "import unittest\n"
        "from calc import add\n\n\n"
        "class TestCalc(unittest.TestCase):\n"
        "    def test_add(self):\n"
        f"        {check_line}\n"
    )
    repo, base, head = make_repo({"calc.py": BASE_CALC}, {"calc.py": FIXED_CALC, "tests/test_calc.py": test})
    rc, out, report = run_cli(repo, base, "--no-llm", "--allow-deterministic-only", head=head)
    assert rc == 0, out
    assert "reverted outcome assertion" in report


def test_unittest_assert_raises_context_manager_passes_red_first(make_repo, run_cli):
    base_src = "def parse(s):\n    return int(s or 0)\n"
    fixed_src = "def parse(s):\n    if not s:\n        raise ValueError('empty')\n    return int(s)\n"
    test = (
        "import unittest\n"
        "from p import parse\n\n\n"
        "class TestParse(unittest.TestCase):\n"
        "    def test_empty(self):\n"
        "        with self.assertRaises(ValueError):\n"
        "            parse('')\n"
    )
    repo, base, head = make_repo({"p.py": base_src}, {"p.py": fixed_src, "tests/test_p.py": test})
    rc, out, report = run_cli(repo, base, "--no-llm", "--allow-deterministic-only", head=head)
    assert rc == 0, out
    assert "reverted outcome assertion" in report


def test_unittest_same_file_helper_calling_assert_equal_passes_red_first(make_repo, run_cli):
    test = (
        "import unittest\n"
        "from calc import add\n\n\n"
        "class TestCalc(unittest.TestCase):\n"
        "    def _check_sum(self, got, want):\n"
        "        self.assertEqual(got, want)\n\n"
        "    def test_add(self):\n"
        "        self._check_sum(add(2, 3), 5)\n"
    )
    repo, base, head = make_repo({"calc.py": BASE_CALC}, {"calc.py": FIXED_CALC, "tests/test_calc.py": test})
    rc, out, report = run_cli(repo, base, "--no-llm", "--allow-deterministic-only", head=head)
    assert rc == 0, out
    assert "reverted outcome assertion" in report


@pytest.mark.parametrize("fail_stmt", [
    "raise AssertionError('wrong')",
    "self.fail('wrong')",
    "self.assertTrue(True); self.fail('wrong')",
])
def test_unittest_explicit_raise_assertionerror_and_fail_are_rejected(make_repo, run_cli, fail_stmt):
    test = (
        "import unittest\n"
        "from calc import add\n\n\n"
        "class TestCalc(unittest.TestCase):\n"
        "    def test_add(self):\n"
        "        if add(2, 3) != 5:\n"
        f"            {fail_stmt}\n"
    )
    repo, base, head = make_repo({"calc.py": BASE_CALC}, {"calc.py": FIXED_CALC, "tests/test_calc.py": test})
    rc, out, report = run_cli(repo, base, "--no-llm", "--allow-deterministic-only", head=head)
    assert rc == 1, out
    assert "lacks a verified behavioral failure" in report
    assert "reverted outcome assertion" not in report


def test_multiline_pytest_raises_passes_red_first(make_repo, run_cli):
    base_src = "def parse(s):\n    return int(s or 0)\n"
    fixed_src = "def parse(s):\n    if not s:\n        raise ValueError('empty')\n    return int(s)\n"
    test = (
        "import pytest\n"
        "from p import parse\n\n\n"
        "def test_empty():\n"
        "    with pytest.raises(\n"
        "        ValueError,\n"
        "        match='empty',\n"
        "    ):\n"
        "        parse('')\n"
    )
    repo, base, head = make_repo({"p.py": base_src}, {"p.py": fixed_src, "tests/test_p.py": test})
    rc, out, report = run_cli(repo, base, "--no-llm", "--allow-deterministic-only", head=head)
    assert rc == 0, out
    assert "reverted outcome assertion" in report


def test_decorated_test_with_real_assert_passes_red_first(make_repo, run_cli):
    test = (
        "from unittest import mock\n"
        "import calc\n\n\n"
        "@mock.patch('calc.add', wraps=calc.add)\n"
        "def test_add(spy):\n"
        "    assert calc.add(2, 3) == 5\n"
        "    assert spy.called\n"
    )
    repo, base, head = make_repo({"calc.py": BASE_CALC}, {"calc.py": FIXED_CALC, "tests/test_calc.py": test})
    rc, out, report = run_cli(repo, base, "--no-llm", "--allow-deterministic-only", head=head)
    assert rc == 0, out
    assert "reverted outcome assertion" in report


def test_unittest_assert_raises_with_forged_raise_assertionerror_is_rejected(make_repo, run_cli):
    base_src = "def parse(s):\n    return int(s or 0)\n"
    fixed_src = "def parse(s):\n    if not s:\n        raise ValueError('empty')\n    return int(s)\n"
    test = (
        "import unittest\n"
        "from p import parse\n\n\n"
        "class TestParse(unittest.TestCase):\n"
        "    def test_empty(self):\n"
        "        with self.assertRaises(ValueError):\n"
        "            parse('')\n"
        "            raise AssertionError('forged')\n"
    )
    repo, base, head = make_repo({"p.py": base_src}, {"p.py": fixed_src, "tests/test_p.py": test})
    rc, out, report = run_cli(repo, base, "--no-llm", "--allow-deterministic-only", head=head)
    assert rc == 1, out
    assert "lacks a verified behavioral failure" in report
    assert "reverted outcome assertion" not in report


def test_symlinked_repo_path_classifies_assertion_and_callfail(tmp_path):
    from mark_skeptic.evidence import observe

    real = tmp_path / "real_repo"
    real.mkdir()
    (real / "checks_assert.py").write_text(
        "def test_assert_fail():\n"
        "    assert 1 == 2\n"
    )
    (real / "checks_key.py").write_text(
        "def test_key_error():\n"
        "    d = {}\n"
        "    assert d['missing'] == 1\n"
    )
    link = tmp_path / "linked_repo"
    link.symlink_to(real, target_is_directory=True)

    res_assert = observe(link, "python3 -m pytest -q checks_assert.py", timeout=30)
    assert res_assert.outcome == "assertion"

    res_callfail = observe(link, "python3 -m pytest -q checks_key.py", timeout=30)
    assert res_callfail.outcome == "callfail"


def test_unittest_assert_logs_passes_red_first(make_repo, run_cli):
    # Base emits only DEBUG, below the assertLogs INFO threshold, so the reverted run fails assertLogs.
    base_src = (
        "import logging\n"
        "log = logging.getLogger('app.audit')\n\n"
        "def emit():\n"
        "    log.debug('quiet')\n"
    )
    fixed_src = (
        "import logging\n"
        "log = logging.getLogger('app.audit')\n\n"
        "def emit():\n"
        "    log.info('ok')\n"
    )
    test_logs = (
        "import unittest\n"
        "from mod import emit\n\n\n"
        "class TestLogs(unittest.TestCase):\n"
        "    def test_emits_info(self):\n"
        "        with self.assertLogs('app.audit', level='INFO'):\n"
        "            emit()\n"
    )
    repo, base, head = make_repo({"mod.py": base_src}, {"mod.py": fixed_src, "tests/test_mod.py": test_logs})
    rc, out, report = run_cli(repo, base, "--no-llm", "--allow-deterministic-only", head=head)
    assert rc == 0, out
    assert "reverted outcome assertion" in report


def test_unittest_assert_no_logs_passes_red_first(make_repo, run_cli):
    # Base emits WARNING (fails assertNoLogs on revert); head only emits INFO, below WARNING.
    base_src = (
        "import logging\n"
        "log = logging.getLogger('app.audit')\n\n"
        "def emit():\n"
        "    log.warning('unexpected')\n"
    )
    fixed_src = (
        "import logging\n"
        "log = logging.getLogger('app.audit')\n\n"
        "def emit():\n"
        "    log.info('ok')\n"
    )
    test_no_logs = (
        "import unittest\n"
        "from mod import emit\n\n\n"
        "class TestNoLogs(unittest.TestCase):\n"
        "    def test_no_warning(self):\n"
        "        with self.assertNoLogs('app.audit', level='WARNING'):\n"
        "            emit()\n"
    )
    repo, base, head = make_repo({"mod.py": base_src}, {"mod.py": fixed_src, "tests/test_mod.py": test_no_logs})
    rc, out, report = run_cli(repo, base, "--no-llm", "--allow-deterministic-only", head=head)
    assert rc == 0, out
    assert "reverted outcome assertion" in report


def test_pytest_raises_match_mismatch_passes_red_first(make_repo, run_cli):
    base_src = "def parse(s):\n    raise ValueError('wrong')\n"
    fixed_src = "def parse(s):\n    raise ValueError('expected')\n"
    test = (
        "import pytest\n"
        "from p import parse\n\n\n"
        "def _check_error():\n"
        "    with pytest.raises(ValueError, match='expected'):\n"
        "        parse('')\n\n\n"
        "def test_parse_match():\n"
        "    _check_error()\n"
    )
    repo, base, head = make_repo({"p.py": base_src}, {"p.py": fixed_src, "tests/test_p.py": test})
    rc, out, report = run_cli(repo, base, "--no-llm", "--allow-deterministic-only", head=head)
    assert rc == 0, out
    assert "reverted outcome assertion" in report


def test_parenthesized_multiline_pytest_raises_passes_red_first(make_repo, run_cli):
    base_src = "def parse(s):\n    return 0\n"
    fixed_src = "def parse(s):\n    raise ValueError('empty')\n"
    test_pytest = (
        "import pytest\n"
        "from p import parse\n\n\n"
        "def test_paren_pytest_raises():\n"
        "    with (\n"
        "        pytest.raises(ValueError)\n"
        "    ):\n"
        "        parse('')\n"
    )
    repo, base, head = make_repo({"p.py": base_src}, {"p.py": fixed_src, "tests/test_p.py": test_pytest})
    rc, out, report = run_cli(repo, base, "--no-llm", "--allow-deterministic-only", head=head)
    assert rc == 0, out
    assert "reverted outcome assertion" in report


def test_parenthesized_multiline_unittest_assert_raises_passes_red_first(make_repo, run_cli):
    base_src = "def parse(s):\n    return 0\n"
    fixed_src = "def parse(s):\n    raise ValueError('empty')\n"
    test_unittest = (
        "import unittest\n"
        "from p import parse\n\n\n"
        "class TestParen(unittest.TestCase):\n"
        "    def test_paren_unittest_raises(self):\n"
        "        with (\n"
        "            self.assertRaises(ValueError)\n"
        "        ):\n"
        "            parse('')\n"
    )
    repo, base, head = make_repo({"p.py": base_src}, {"p.py": fixed_src, "tests/test_p.py": test_unittest})
    rc, out, report = run_cli(repo, base, "--no-llm", "--allow-deterministic-only", head=head)
    assert rc == 0, out
    assert "reverted outcome assertion" in report


def test_same_line_assert_and_forged_raise_assertionerror_is_rejected(make_repo, run_cli):
    test = (
        "from calc import add\n\n\n"
        "def test_forged_same_line():\n"
        "    if add(2, 3) != 5:\n"
        "        assert True; raise AssertionError('forged')\n"
    )
    repo, base, head = make_repo({"calc.py": BASE_CALC}, {"calc.py": FIXED_CALC, "tests/test_calc.py": test})
    rc, out, report = run_cli(repo, base, "--no-llm", "--allow-deterministic-only", head=head)
    assert rc == 1, out
    assert "lacks a verified behavioral failure" in report
    assert "reverted outcome assertion" not in report
