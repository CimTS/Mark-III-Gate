"""Compound gate commands: 'node --test ... && <check>' and 'pytest ... && <check>'."""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from mark_skeptic import gate, node_observer, red_first
from mark_skeptic.evidence import observe as pytest_observe

NODE = shutil.which("node") is not None
needs_node = pytest.mark.skipif(not NODE, reason="node is not installed")

PASS_TEST = (
    'import { test } from "node:test";\n'
    'import assert from "node:assert/strict";\n'
    'test("one", () => { assert.equal(1, 1); });\n'
    'test("two", () => { assert.equal(2, 2); });\n'
)
FAIL_TEST = PASS_TEST.replace("assert.equal(2, 2)", "assert.equal(2, 3)")
NODE_CMD = "node --test --test-reporter=tap tests/*.test.mjs"
# Prints a non-TAP line, like a release/consistency check run after the suite.
CHECK_OK = 'console.log("Verified 3 files.");\n'
CHECK_BAD = 'console.log("mismatch");\nprocess.exit(1);\n'


def _node_tree(tmp_path: Path, test_src: str = PASS_TEST, check: str = CHECK_OK) -> Path:
    work = tmp_path / "work"
    (work / "tests").mkdir(parents=True)
    (work / "tests" / "a.test.mjs").write_text(test_src)
    (work / "check.mjs").write_text(check)
    return work


def _py_tree(tmp_path: Path, body: str = "def test_a():\n    assert True\n\ndef test_b():\n    assert True\n",
             check: str = "print('synced')\n") -> Path:
    work = tmp_path / "work"
    (work / "tests").mkdir(parents=True)
    (work / "tests" / "test_x.py").write_text(body)
    (work / "check.py").write_text(check)
    return work


# ---------- node ----------

@needs_node
def test_node_compound_gate_passes_and_counts_node_tests(tmp_path):
    work = _node_tree(tmp_path)
    res = gate.run_gate(work, f"{NODE_CMD} && node check.mjs", runner="node")
    assert res.passed, res.detail
    assert res.count == 2


@needs_node
def test_node_compound_gate_fails_when_trailing_check_fails(tmp_path):
    work = _node_tree(tmp_path, check=CHECK_BAD)
    res = gate.run_gate(work, f"{NODE_CMD} && node check.mjs", runner="node")
    assert not res.passed


@needs_node
def test_node_compound_gate_fails_when_tests_fail_even_with_true(tmp_path):
    work = _node_tree(tmp_path, test_src=FAIL_TEST)
    res = gate.run_gate(work, f"{NODE_CMD} && true", runner="node")
    assert not res.passed


@needs_node
def test_node_compound_gate_three_segments(tmp_path):
    work = _node_tree(tmp_path)
    res = gate.run_gate(work, f"{NODE_CMD} && node check.mjs && node check.mjs", runner="node")
    assert res.passed, res.detail
    assert res.count == 2
    (work / "check.mjs").write_text(CHECK_BAD)
    assert not gate.run_gate(work, f"{NODE_CMD} && node check.mjs && true", runner="node").passed
    assert not gate.run_gate(work, f"{NODE_CMD} && true && node check.mjs", runner="node").passed


@needs_node
def test_node_compound_gate_respects_baseline(tmp_path):
    work = _node_tree(tmp_path)
    ok = gate.run_gate(work, f"{NODE_CMD} && node check.mjs", runner="node", baseline_count=2)
    assert ok.passed, ok.detail
    low = gate.run_gate(work, f"{NODE_CMD} && node check.mjs", runner="node", baseline_count=3)
    assert not low.passed
    assert low.dropped == 1


@needs_node
@pytest.mark.parametrize("sep", ["||", ";", "|", "&"])
def test_node_gate_other_shell_operators_fail_closed(tmp_path, sep):
    # A failing suite must never be masked by '|| true' or ';' and pipes hide exit codes.
    work = _node_tree(tmp_path, test_src=FAIL_TEST)
    res = gate.run_gate(work, f"{NODE_CMD} {sep} true", runner="node")
    assert not res.passed
    work2 = _node_tree(tmp_path / "passing")
    assert not gate.run_gate(work2, f"{NODE_CMD} {sep} true", runner="node").passed


@needs_node
def test_node_compound_gate_first_segment_must_be_node(tmp_path):
    work = _node_tree(tmp_path)
    assert not gate.run_gate(work, f"true && {NODE_CMD}", runner="node").passed


@needs_node
def test_node_quoted_operator_is_not_a_chain(tmp_path):
    work = _node_tree(tmp_path)
    res = gate.run_gate(work, 'node --test --test-reporter=tap --test-name-pattern "one &&|two" tests/*.test.mjs',
                        runner="node")
    assert res.passed, res.detail


@needs_node
def test_node_simple_gate_unchanged(tmp_path):
    work = _node_tree(tmp_path)
    res = gate.run_gate(work, NODE_CMD, runner="node")
    assert res.passed and res.count == 2


@needs_node
@pytest.mark.parametrize("cmd", [
    f"{NODE_CMD} && true",
    f"{NODE_CMD} || true",
    f"{NODE_CMD}; true",
    f"{NODE_CMD} | cat",
])
def test_node_observer_rejects_compound_test_cmd(tmp_path, cmd):
    work = _node_tree(tmp_path, test_src=FAIL_TEST)
    assert node_observer.split_node_cmd(cmd) is None
    res = node_observer.observe(work, cmd, 60)
    assert not res.ok
    assert res.outcome == "unsupported"


@needs_node
def test_node_red_first_compound_test_cmd_never_green(tmp_path, make_repo):
    repo, base, _head = make_repo(
        {"foo.mjs": "export const x = 1;\n", "tests/a.test.mjs": FAIL_TEST},
        {"foo.mjs": "export const x = 2;\n"},
    )
    red = red_first.check(repo, base, ["foo.mjs"], f"{NODE_CMD} || true", 60, runner="node")
    assert not (red.red and red.green)


# ---------- pytest (sibling observer) ----------

def test_pytest_compound_gate_passes_and_counts(tmp_path):
    work = _py_tree(tmp_path)
    res = gate.run_gate(work, "python3 -m pytest -q tests && python3 check.py", runner="pytest")
    assert res.passed, res.detail
    assert res.count == 2


def test_pytest_compound_gate_fails_when_trailing_check_fails(tmp_path):
    work = _py_tree(tmp_path, check="raise SystemExit(3)\n")
    assert not gate.run_gate(work, "python3 -m pytest -q tests && python3 check.py", runner="pytest").passed


def test_pytest_compound_gate_fails_when_tests_fail(tmp_path):
    work = _py_tree(tmp_path, body="def test_a():\n    assert False\n")
    assert not gate.run_gate(work, "python3 -m pytest -q tests && true", runner="pytest").passed


@pytest.mark.parametrize("sep", ["||", ";", "|"])
def test_pytest_gate_other_shell_operators_fail_closed(tmp_path, sep):
    work = _py_tree(tmp_path, body="def test_a():\n    assert False\n")
    assert not gate.run_gate(work, f"python3 -m pytest -q tests {sep} true", runner="pytest").passed
    ok = _py_tree(tmp_path / "ok")
    assert not gate.run_gate(ok, f"python3 -m pytest -q tests {sep} true", runner="pytest").passed


def test_pytest_compound_gate_respects_baseline(tmp_path):
    work = _py_tree(tmp_path)
    assert gate.run_gate(work, "python3 -m pytest -q tests && python3 check.py", runner="pytest",
                         baseline_count=2).passed
    low = gate.run_gate(work, "python3 -m pytest -q tests && python3 check.py", runner="pytest", baseline_count=3)
    assert not low.passed and low.dropped == 1


def test_pytest_observer_compound_test_cmd_not_credited(tmp_path):
    work = _py_tree(tmp_path, body="def test_a():\n    assert False\n")
    assert not pytest_observe(work, "python3 -m pytest -q tests || true", 60).ok


# ---------- tap (sibling observer: strict stdout parser) ----------

def _tap_tree(tmp_path: Path) -> Path:
    work = tmp_path / "work"
    work.mkdir()
    (work / "tap.sh").write_text("echo 'TAP version 13'\necho 1..2\necho 'ok 1 - a'\necho 'ok 2 - b'\n")
    (work / "check.sh").write_text("echo checked\n")
    (work / "bad.sh").write_text("echo bad\nexit 4\n")
    return work


def test_tap_compound_command_passes(tmp_path):
    from mark_skeptic import tap_observer
    work = _tap_tree(tmp_path)
    res = tap_observer.observe(work, "bash tap.sh && bash check.sh", 30)
    assert res.ok, (res.rc, res.outcome)
    assert len(res.cases) == 2
    g = gate.run_gate(work, "bash tap.sh && bash check.sh", runner="tap")
    assert g.passed and g.count == 2, g.detail


def test_tap_compound_command_fails_when_trailing_check_fails(tmp_path):
    from mark_skeptic import tap_observer
    work = _tap_tree(tmp_path)
    assert not tap_observer.observe(work, "bash tap.sh && bash bad.sh", 30).ok
    assert not gate.run_gate(work, "bash tap.sh && bash bad.sh", runner="tap").passed


def test_tap_compound_command_fails_when_tap_fails(tmp_path):
    from mark_skeptic import tap_observer
    work = _tap_tree(tmp_path)
    (work / "tap.sh").write_text("echo 'TAP version 13'\necho 1..2\necho 'ok 1 - a'\necho 'not ok 2 - b'\nexit 1\n")
    assert not tap_observer.observe(work, "bash tap.sh && true", 30).ok
    assert not gate.run_gate(work, "bash tap.sh && true", runner="tap").passed
