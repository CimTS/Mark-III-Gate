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
