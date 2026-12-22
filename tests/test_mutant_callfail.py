"""Mutant kills by call-phase exceptions raised in the test body (KeyError, AttributeError, ...)."""
from __future__ import annotations

import pytest

PROD = '''class Item:
    def __init__(self, name):
        self.name = name


def stale():
    q = {"name": "a"}
    q["stale"] = True
    return [q]


def items():
    out = []
    q = Item("a")
    out.append(q)
    return out


def pair():
    return (1, 2)
'''

TEST = '''import stale_mod
from stale_mod import Item, items, pair, stale


def test_stale():
    assert stale()[0]["stale"] is True


def test_item():
    assert items()[0].name == "a"


def test_item_type():
    assert items()[0].name.upper() == "A"


def test_pair():
    assert pair()[1] == 2


def test_pairs_second():
    assert pair()[1] > 0
'''


def shape_repo(make_repo, test=TEST, prod=PROD):
    repo, base, head = make_repo({"stale_mod.py": BASE},
                                 {"stale_mod.py": prod, "tests/test_stale.py": test})
    return repo, base, head


LLM = ("--llm-model", "fake")
BASE = (PROD.replace('q["stale"] = True', 'q["stale"] = False')
        .replace('    out.append(q)', '    out.append(q)  # keep')
        .replace('    return (1, 2)', '    return (1, 0)'))


@pytest.mark.parametrize("old,new", [
    ('    q["stale"] = True\n', "    pass\n"),
    ('q["stale"] = True', 'q["inactive"] = True'),
    ("    out.append(q)\n", "    out.append(Item('a').name)\n"),
    ("    out.append(q)\n", "    pass\n"),
    ("    return (1, 2)\n", "    return (1,)\n"),
])
def test_call_phase_shape_exception_in_test_body_kills_mutant(make_repo, run_cli, fake_llm, old, new):
    repo, base, head = shape_repo(make_repo)
    fake_llm.mutants = [{"path": "stale_mod.py", "old": old, "new": new}]
    rc, _out, report = run_cli(repo, base, "--llm-url", fake_llm.url, *LLM, head=head)
    assert rc == 0, report
    assert "VERDICT: REAL" in report
    assert "Mutants: 1/1 killed" in report
    assert "no completed behavioral failure" not in report


@pytest.mark.parametrize("body,base_prod", [
    ("    stale()[0]['stale']\n    assert False\n", "def stale():\n    return [{'name': 'a'}]\n"),
    ("    items()[0].missing\n    assert False\n", "def items():\n    return [object()]\n"),
    ("    len(stale()[0]['nope'])\n    assert False\n", "def stale():\n    return [{'name': 'a'}]\n"),
])
def test_red_first_test_body_exception_on_base_is_not_red(make_repo, run_cli, body, base_prod):
    # Base lacks the keys/attributes, so the reverted run raises KeyError/AttributeError/TypeError
    # in the test body. That must not count as a red-first failure.
    prod = PROD
    test = "import stale_mod\nfrom stale_mod import items, stale\n\n\ndef test_shape():\n" + body
    repo, base, head = make_repo({"stale_mod.py": base_prod},
                                 {"stale_mod.py": prod, "tests/test_stale.py": test})
    rc, _out, report = run_cli(repo, base, "--no-llm", "--allow-deterministic-only", head=head)
    assert rc == 1, report
    assert "VERDICT: WEAK" in report
    assert "lacks a verified behavioral failure" in report


def test_mutant_causing_fixture_setup_error_is_error(make_repo, run_cli, fake_llm):
    # The reverted fixture must complete. Only the mutant should break setup.
    base_prod = BASE + "\n\ndef limit():\n    return 2\n"
    prod = PROD + "\n\ndef limit():\n    return 3\n"
    test = TEST + '''

import pytest


@pytest.fixture
def lim():
    return 10 // stale_mod.limit()


def test_limit(lim):
    assert lim == 3
'''
    repo, base, head = make_repo({"stale_mod.py": base_prod},
                                 {"stale_mod.py": prod, "tests/test_stale.py": test})
    fake_llm.mutants = [{"path": "stale_mod.py", "old": "    return 3\n", "new": "    return 0\n"}]
    rc, _out, report = run_cli(repo, base, "--llm-url", fake_llm.url, *LLM, head=head)
    assert rc == 1, report
    assert "reverted outcome assertion" in report
    assert "mutant m1 error" in report
    assert "no completed behavioral failure" in report
    assert "Mutants: 0/1 killed" in report


def test_mutant_causing_collection_import_error_is_error(make_repo, run_cli, fake_llm):
    prod = "import json\n" + PROD
    repo, base, head = shape_repo(make_repo, prod=prod)
    fake_llm.mutants = [{"path": "stale_mod.py", "old": "import json\n", "new": "import json_missing_module\n"}]
    rc, _out, report = run_cli(repo, base, "--llm-url", fake_llm.url, *LLM, head=head)
    assert rc == 1, report
    assert "mutant m1 error" in report and "no completed behavioral failure" in report, report
    assert "Mutants: 0/1 killed" in report


def test_mutant_causing_call_phase_import_error_in_test_body_is_error(make_repo, run_cli, fake_llm):
    # The test body imports a module named by production. The mutant names a missing
    # module, so ModuleNotFoundError is raised from the test body during call. An import
    # failure is not behavioral evidence and stays an error.
    prod = PROD + "\n\nNAME = \'json\'\n"
    base_prod = BASE + "\n\nNAME = \'json.decoder\'\n"
    test = TEST + "\n\ndef test_named_import():\n    __import__(stale_mod.NAME)\n"
    repo, base, head = make_repo({"stale_mod.py": base_prod},
                                 {"stale_mod.py": prod, "tests/test_stale.py": test})
    fake_llm.mutants = [{"path": "stale_mod.py", "old": "NAME = \'json\'", "new": "NAME = \'no_such_module_xyz\'"}]
    _rc, _out, report = run_cli(repo, base, "--llm-url", fake_llm.url, *LLM, head=head)
    assert "Mutants: 0/1 killed" in report, report
    assert "mutant m1 error" in report, report
