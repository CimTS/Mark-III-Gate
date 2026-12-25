"""Behavioral tests for additive test-only verification on an already-green base."""
from __future__ import annotations

import hashlib
import json

import pytest

FIXED_CALC = "def add(a, b):\n    return a + b\n"
BASE_TEST = (
    "from calc import add\n\n\n"
    "def test_add():\n"
    "    assert add(2, 3) == 5\n"
)


def test_additive_modified_python_test_on_green_base_is_real(make_repo, run_cli):
    head_test = BASE_TEST + "\n\ndef test_add_one():\n    assert add(1, 1) == 2\n"
    repo, base, head = make_repo(
        {"calc.py": FIXED_CALC, "tests/test_calc.py": BASE_TEST},
        {"tests/test_calc.py": head_test},
    )
    rc, _, report = run_cli(repo, base, "--test-only", head=head)
    assert rc == 0, report
    assert "VERDICT: REAL" in report
    assert "Mode: test-only" in report
    assert "Red-first (test-only): base outcome additive-assertion" in report
    assert "(2 case(s))" in report
    assert "Gate: PASS" in report
    assert "LLM: skipped (test-only mode)" in report


def test_additive_brand_new_python_test_file_on_green_base_is_real(make_repo, run_cli):
    repo, base, head = make_repo(
        {"calc.py": FIXED_CALC},
        {"tests/test_calc.py": BASE_TEST},
    )
    rc, _, report = run_cli(repo, base, "--test-only", head=head)
    assert rc == 0, report
    assert "VERDICT: REAL" in report
    assert "Mode: test-only" in report
    assert "Red-first (test-only): base outcome additive-assertion" in report
    assert "(1 case(s))" in report


def test_additive_generic_runner_check_helper_is_real(make_repo, run_cli):
    payload = b"hello-asset-bytes"
    digest = hashlib.sha256(payload).hexdigest()
    manifest = json.dumps({"files": [{"path": "item.bin", "sha256": digest, "bytes": len(payload)}]})
    base_script = (
        "import hashlib, json, pathlib, sys\n"
        "failures = 0\n"
        "def check(ok, msg):\n"
        "    global failures\n"
        "    if not ok:\n"
        "        failures += 1\n"
        "        print('FAIL:', msg)\n"
        "check(pathlib.Path('assets/item.bin').exists(), 'item exists')\n"
        "sys.exit(0 if failures == 0 else 1)\n"
    )
    head_script = (
        "import hashlib, json, pathlib, sys\n"
        "failures = 0\n"
        "def check(ok, msg):\n"
        "    global failures\n"
        "    if not ok:\n"
        "        failures += 1\n"
        "        print('FAIL:', msg)\n"
        "check(pathlib.Path('assets/item.bin').exists(), 'item exists')\n"
        "data = json.loads(pathlib.Path('assets/manifest.json').read_text())\n"
        "check(len(data['files']) == 1, 'manifest has 1 entry')\n"
        "for entry in data['files']:\n"
        "    raw = pathlib.Path('assets/' + entry['path']).read_bytes()\n"
        "    check(hashlib.sha256(raw).hexdigest() == entry['sha256'], 'sha256 matches')\n"
        "    check(len(raw) == entry['bytes'], 'byte length matches')\n"
        "sys.exit(0 if failures == 0 else 1)\n"
    )
    repo, base, head = make_repo(
        {
            "assets/item.bin": payload.decode("ascii"),
            "assets/manifest.json": manifest,
            "tests/test_manifest.py": base_script,
        },
        {"tests/test_manifest.py": head_script},
    )
    rc, _, report = run_cli(
        repo, base, "--test-only", "--runner", "generic",
        "--test-cmd", "python3 tests/test_manifest.py",
        "--gate-cmd", "python3 tests/test_manifest.py",
        head=head,
    )
    assert rc == 0, report
    assert "VERDICT: REAL" in report
    assert "Red-first (test-only): base outcome additive-assertion" in report


def test_additive_node_strict_equal_on_green_base_is_real(make_repo, run_cli):
    math_mjs = "export function add(a, b) { return a + b; }\n"
    base_node = (
        "import test from 'node:test';\n"
        "import assert from 'node:assert/strict';\n"
        "import { add } from '../math.mjs';\n"
        "test('adds', () => { assert.strictEqual(add(2, 3), 5); });\n"
    )
    head_node = base_node + "test('adds one', () => { assert.strictEqual(add(1, 1), 2); });\n"
    repo, base, head = make_repo(
        {"math.mjs": math_mjs, "tests/math.test.mjs": base_node},
        {"tests/math.test.mjs": head_node},
    )
    rc, _, report = run_cli(repo, base, "--test-only", "--runner", "node", head=head)
    assert rc == 0, report
    assert "VERDICT: REAL" in report
    assert "Red-first (test-only): base outcome additive-assertion" in report


@pytest.mark.parametrize("name,extra", [
    ("assert_true", "\n\ndef test_taut():\n    assert True\n"),
    ("literal_eq", "\n\ndef test_taut():\n    assert 1 == 1\n"),
    ("self_eq", "\n\ndef test_taut():\n    x = add(1, 1)\n    assert x == x\n"),
    ("len_ge_zero", "\n\ndef test_taut():\n    assert len([add(1, 1)]) >= 0\n"),
    ("weak_neq_literal", "\n\ndef test_taut():\n    assert str(add(1, 1)) != '0000'\n"),
    ("comment_only", "\n# just a comment\n"),
    ("uncalled_helper", "\n\ndef _dead_helper():\n    assert add(1, 1) == 2\n"),
])
def test_additive_rejects_tautologies_and_dead_assertions(make_repo, run_cli, name, extra):
    repo, base, head = make_repo(
        {"calc.py": FIXED_CALC, "tests/test_calc.py": BASE_TEST},
        {"tests/test_calc.py": BASE_TEST + extra},
    )
    rc, _, report = run_cli(repo, base, "--test-only", head=head)
    assert rc == 1, f"{name} should be WEAK:\n{report}"
    assert "VERDICT: WEAK" in report
    assert "Gate: skipped" in report


def test_additive_brand_new_file_with_assert_true_is_rejected(make_repo, run_cli):
    repo, base, head = make_repo(
        {"calc.py": FIXED_CALC},
        {"tests/test_calc.py": "def test_taut():\n    assert True\n"},
    )
    rc, _, report = run_cli(repo, base, "--test-only", head=head)
    assert rc == 1, report
    assert "VERDICT: WEAK" in report
    assert "Gate: skipped" in report


def test_additive_rejects_dropping_existing_passing_case(make_repo, run_cli):
    base_two = (
        BASE_TEST
        + "\n\ndef test_second():\n    assert add(3, 4) == 7\n"
    )
    head_replaced = (
        BASE_TEST
        + "\n\ndef test_replacement():\n    assert add(1, 1) == 2\n"
    )
    repo, base, head = make_repo(
        {"calc.py": FIXED_CALC, "tests/test_calc.py": base_two},
        {"tests/test_calc.py": head_replaced},
    )
    rc, _, report = run_cli(repo, base, "--test-only", head=head)
    assert rc == 1, report
    assert "VERDICT: WEAK" in report
    assert "dropped or renamed" in report


from mark_skeptic import test_only_mutants as tom


@pytest.mark.parametrize("line,want_sub", [
    ("    assert add(1, 1) == 2", "add(1, 1) != 2"),
    ("    assert result is None", "result is not None"),
    ("    assert 'ok' in result", "'ok' not in result"),
    ("    check(items.size()==11, 'count')", "items.size()!=11"),
    ("    check(FileAccess.file_exists(kpath), 'exists')", "not (FileAccess.file_exists(kpath))"),
    ("    check(ok, 'a == b')", "not (ok)"),
    ("    self.assertEqual(actual, 42)", "self.assertNotEqual(actual, 42)"),
    ("    expect(actual).toBe(42)", "expect(actual).not.toBe(42)"),
    ("    assertTrue(flag)", "assertFalse(flag)"),
    ("    assert not errors", "assert errors"),
])
def test_unit_extracts_strong_assertion_mutants(line, want_sub):
    assert tom._is_assertion_line(line)
    m = (
        tom._mutate_comparison("tests/t.py", 1, line)
        or tom._mutate_helper_call("tests/t.py", 1, line)
        or tom._mutate_predicate("tests/t.py", 1, line)
    )
    assert m is not None, f"expected mutant for: {line}"
    assert want_sub in m.new_line, f"got {m.new_line!r}"


@pytest.mark.parametrize("line", [
    "    assert True",
    "    assert not False",
    "    assert True  # x == y",
    "    assert 1 == 1",
    "    assert 'a' == 'a'",
    "    assert x == x",
    "    assert len(items) >= 0",
    "    assert 0 <= len(items)",
    "    assert items.length > -1",
    "    assert sha != '0000'",
    "    assert result is not None",
    "    assert 'bad' not in result",
    "    check(true, 'ok')",
    "    check(not false, 'ok')",
    "    check(files.size() >= 0, 'ok')",
    "    check(sha != '0000', 'ok')",
    "    self.assertEqual(1, 1)",
    "    self.assertEqual(x, x)",
    "    expect(1).toBe(1)",
    "    expect(x).toBe(x)",
    "    assertTrue(True)",
])
def test_unit_rejects_tautological_assertions(line):
    m = (
        tom._mutate_comparison("tests/t.py", 1, line)
        or tom._mutate_helper_call("tests/t.py", 1, line)
        or tom._mutate_predicate("tests/t.py", 1, line)
    )
    assert m is None, f"should reject tautology {line!r}, got {m!r}"


@pytest.mark.parametrize("extra", [
    "check(True, 'ok')\\n",
    "check(len(data['files']) >= 0, 'ok')\\n",
    "check(hashlib.sha256(raw).hexdigest() != '0000', 'ok')\\n",
])
def test_additive_generic_runner_rejects_tautological_check_helpers(make_repo, run_cli, extra):
    payload = b"hello-asset-bytes"
    digest = hashlib.sha256(payload).hexdigest()
    manifest = json.dumps({"files": [{"path": "item.bin", "sha256": digest, "bytes": len(payload)}]})
    base_script = (
        "import hashlib, json, pathlib, sys\\n"
        "failures = 0\\n"
        "def check(ok, msg):\\n"
        "    global failures\\n"
        "    if not ok:\\n"
        "        failures += 1\\n"
        "data = json.loads(pathlib.Path('assets/manifest.json').read_text())\\n"
        "raw = pathlib.Path('assets/item.bin').read_bytes()\\n"
        "check(pathlib.Path('assets/item.bin').exists(), 'item exists')\\n"
        "sys.exit(0 if failures == 0 else 1)\\n"
    )
    head_script = base_script.replace("sys.exit(", extra + "sys.exit(")
    repo, base, head = make_repo(
        {
            "assets/item.bin": payload.decode("ascii"),
            "assets/manifest.json": manifest,
            "tests/test_manifest.py": base_script,
        },
        {"tests/test_manifest.py": head_script},
    )
    rc, _, report = run_cli(
        repo, base, "--test-only", "--runner", "generic",
        "--test-cmd", "python3 tests/test_manifest.py",
        "--gate-cmd", "python3 tests/test_manifest.py",
        head=head,
    )
    assert rc == 1, report
    assert "VERDICT: WEAK" in report
    assert "Gate: skipped" in report
