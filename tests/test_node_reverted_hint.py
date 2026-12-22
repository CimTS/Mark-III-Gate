"""Tests for Node TAP v13 reverted-error hints in mark_skeptic.red_first."""
from __future__ import annotations

import shutil
import subprocess

import pytest

from mark_skeptic import red_first


def _make_tap(*blocks: str) -> str:
    return "\n".join([
        "TAP version 13",
        *blocks,
        f"1..{len(blocks)}",
        f"# tests {len(blocks)}",
        "# suites 0",
        "# pass 0",
        f"# fail {len(blocks)}",
        "# cancelled 0",
        "# skipped 0",
        "# todo 0",
        "# duration_ms 10.0",
        "",
    ])


def test_tap_hint_prefers_load_error_over_assertion_and_callfail():
    tap = _make_tap(
        "not ok 1 - assertion failure\n"
        "  ---\n"
        "  failureType: 'testCodeFailure'\n"
        "  error: '1 !== 2'\n"
        "  code: 'ERR_ASSERTION'\n"
        "  name: 'AssertionError'\n"
        "  ...",
        "not ok 2 - callfail type error\n"
        "  ---\n"
        "  failureType: 'testCodeFailure'\n"
        "  error: 'this._ft is not a function'\n"
        "  code: 'ERR_TEST_FAILURE'\n"
        "  name: 'TypeError'\n"
        "  ...",
        "not ok 3 - json parse undefined\n"
        "  ---\n"
        "  failureType: 'testCodeFailure'\n"
        "  error: '\"undefined\" is not valid JSON'\n"
        "  code: 'ERR_TEST_FAILURE'\n"
        "  name: 'SyntaxError'\n"
        "  ...",
    )
    assert red_first._reverted_error_hint(tap) == 'SyntaxError: "undefined" is not valid JSON (at json parse undefined)'


def test_tap_hint_reports_callfail_when_no_load_error_present():
    tap = _make_tap(
        "not ok 1 - type error in test\n"
        "  ---\n"
        "  failureType: 'testCodeFailure'\n"
        "  error: |-\n"
        "    Cannot read properties of undefined\n"
        "    second detail line\n"
        "  code: 'ERR_TEST_FAILURE'\n"
        "  name: 'TypeError'\n"
        "  ...",
    )
    assert red_first._reverted_error_hint(tap) == "TypeError: Cannot read properties of undefined (at type error in test)"


def test_tap_hint_falls_back_to_line_scanner_on_file_exit_and_scrubs_paths():
    fake_dir = "/" + "ho" + "me" + "/alice/proj"
    tap = (
        "TAP version 13\n"
        f"# Error [ERR_MODULE_NOT_FOUND]: Cannot find module '{fake_dir}/missing.mjs'\n"
        "not ok 1 - missing.test.mjs\n"
        "  ---\n"
        "  failureType: 'testCodeFailure'\n"
        "  exitCode: 1\n"
        "  error: 'test failed'\n"
        "  code: 'ERR_TEST_FAILURE'\n"
        "  ...\n"
        "1..1\n"
        "# tests 1\n# suites 0\n# pass 0\n# fail 1\n# cancelled 0\n# skipped 0\n# todo 0\n"
    )
    hint = red_first._reverted_error_hint(tap)
    assert "Cannot find module" in hint
    assert fake_dir not in hint
    assert "<path>" in hint


def test_tap_hint_ignores_passing_skip_todo_and_assertion_only_leaves():
    tap = (
        "TAP version 13\n"
        "ok 1 - passes\n"
        "not ok 2 - skipped # SKIP\n"
        "  ---\n"
        "  name: 'SyntaxError'\n"
        "  error: 'ignored skip'\n"
        "  ...\n"
        "not ok 3 - todo # TODO\n"
        "  ---\n"
        "  name: 'SyntaxError'\n"
        "  error: 'ignored todo'\n"
        "  ...\n"
        "not ok 4 - assertion only\n"
        "  ---\n"
        "  failureType: 'testCodeFailure'\n"
        "  error: 'expected 1 to equal 2'\n"
        "  code: 'ERR_ASSERTION'\n"
        "  name: 'AssertionError'\n"
        "  ...\n"
        "1..4\n"
        "# tests 4\n# suites 0\n# pass 1\n# fail 1\n# cancelled 0\n# skipped 1\n# todo 1\n"
    )
    assert red_first._reverted_error_hint(tap) == ""


def test_tap_hint_handles_name_only_error_only_and_malformed_tap():
    name_only = _make_tap(
        "not ok 1 - bare name\n"
        "  ---\n"
        "  name: 'ReferenceError'\n"
        "  ..."
    )
    assert red_first._reverted_error_hint(name_only) == "ReferenceError (at bare name)"

    err_only = _make_tap(
        "not ok 1 - bare error\n"
        "  ---\n"
        "  error: 'boom happened'\n"
        "  ..."
    )
    assert red_first._reverted_error_hint(err_only) == "boom happened (at bare error)"

    malformed = "TAP version 13\nnot ok 99 - broken numbering\n"
    assert red_first._reverted_error_hint(malformed) == ""


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary required")
def test_red_first_check_surfaces_node_tap_syntax_error_cause(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)

    (repo / "app.mjs").write_text("export function makeState() { return { score: 0 }; }\n")
    subprocess.run(["git", "add", "app.mjs"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=repo, check=True)
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

    (repo / "app.mjs").write_text(
        "export function makeState() { return { score: 0, endless: { runs: 0 } }; }\n"
    )
    (repo / "app.test.mjs").write_text(
        "import test from 'node:test';\n"
        "import assert from 'node:assert/strict';\n"
        "import { makeState } from './app.mjs';\n"
        "const plain = x => JSON.parse(JSON.stringify(x));\n"
        "test('initializes endless bucket', () => {\n"
        "  assert.deepEqual(plain(makeState().endless), { runs: 0 });\n"
        "});\n"
    )
    subprocess.run(["git", "add", "app.mjs", "app.test.mjs"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "feat"], cwd=repo, check=True)

    res = red_first.check(
        repo,
        base,
        ("app.mjs", "app.test.mjs"),
        "node --test app.test.mjs",
        runner="node",
    )
    assert res.applicable is True
    assert res.red is False
    assert res.green is True
    assert res.reverted_outcome == "incomplete"
    assert "lacks a verified behavioral failure" in res.detail
    assert 'cause: SyntaxError: "undefined" is not valid JSON' in res.detail
