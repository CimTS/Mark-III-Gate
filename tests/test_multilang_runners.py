"""Node (node --test, TAP v13) and generic command runners, plus --runner auto selection."""
from __future__ import annotations

import hashlib
import shutil
import subprocess

import pytest
from conftest import BASE_CALC, FIXED_CALC, GOOD_TEST

from mark_skeptic import cli, generic_observer, node_observer

NODE = shutil.which("node") is not None
needs_node = pytest.mark.skipif(not NODE, reason="node is not installed")

BASE_FOO = "export function add(a, b) {\n  return a - b;\n}\n"
FIXED_FOO = "export function add(a, b) {\n  return a + b;\n}\n"
JS_TEST = (
    'import { test } from "node:test";\n'
    'import assert from "node:assert/strict";\n'
    'import { add } from "../foo.mjs";\n\n'
    'test("adds", () => {\n'
    "  assert.equal(add(2, 3), 5);\n"
    "  assert.equal(add(-1, 4), 3);\n"
    "});\n"
)
JS_TAUTOLOGY = JS_TEST.replace("assert.equal(add(2, 3), 5);\n  assert.equal(add(-1, 4), 3);",
                               "assert.ok([0, 4].includes(add(2, 2)));")
JS_MUT = [{"path": "foo.mjs", "old": "a + b", "new": "a * b"}]
SCOPE = ("--allowed-globs", "*")


def llm_args(fake_llm):
    return ("--llm-url", fake_llm.url, "--llm-model", "fake")


def sha_ok(repo_out):
    side = repo_out.with_name(repo_out.name + ".sha256")
    return side.read_text().split()[0] == hashlib.sha256(repo_out.read_bytes()).hexdigest()


@pytest.fixture
def js_repo(make_repo):
    return make_repo({"foo.mjs": BASE_FOO}, {"foo.mjs": FIXED_FOO, "tests/foo.test.mjs": JS_TEST})


# ---------- runner selection ----------

@pytest.mark.parametrize("requested,changed,test_cmd,want", [
    ("auto", ("calc.py", "tests/test_calc.py"), None, "pytest"),
    ("auto", ("foo.mjs", "tests/foo.test.mjs"), None, "node"),
    ("auto", ("foo.js", "foo.test.js"), None, "node"),
    ("auto", ("foo.cjs", "src/__tests__/foo.test.cjs"), None, "node"),
    ("auto", ("calc.py", "tests/test_calc.py"), "make test", "generic"),
    ("auto", ("foo.mjs",), "node --test tests/foo.test.mjs", "node"),
    ("auto", ("lib.rs",), "cargo test", "generic"),
    ("auto", ("main.go", "main_test.go"), "go test ./...", "generic"),
    ("auto", ("lib.rs",), None, "pytest"),
    ("auto", ("foo.mjs", "tests/foo.test.mjs", "tests/test_x.py"), None, "pytest"),
    ("generic", ("calc.py", "tests/test_calc.py"), "sh run.sh", "generic"),
    ("node", ("calc.py",), None, "node"),
    ("pytest", ("foo.mjs", "tests/foo.test.mjs"), None, "pytest"),
])
def test_runner_auto_selection(requested, changed, test_cmd, want):
    assert cli.select_runner(requested, changed, test_cmd) == want


def test_help_lists_runner(capsys):
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["--help"])
    assert "--runner" in capsys.readouterr().out


# ---------- TAP parsing ----------

def tap_run(cwd, files):
    p = subprocess.run(["node", "--test", "--test-reporter=tap", *files], cwd=cwd, check=False, capture_output=True, text=True)
    return p.returncode, p.stdout + p.stderr


def write(root, name, text):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


@needs_node
def test_tap_pass_with_skip_and_todo(tmp_path):
    write(tmp_path, "a.test.mjs", 'import { test } from "node:test";\n'
          'test("p", () => {});\ntest.skip("s", () => {});\ntest.todo("t");\n')
    rc, out = tap_run(tmp_path, ["a.test.mjs"])
    r = node_observer.classify_tap(rc, out)
    assert (rc, r.outcome, len(r.cases)) == (0, "pass", 3)


@needs_node
@pytest.mark.parametrize("directive", ["skip", "todo"])
def test_red_first_rejects_assertion_replaced_by_skip(make_repo, directive):
    from mark_skeptic import red_first

    tests = (
        'import { test } from "node:test";\n'
        'import assert from "node:assert/strict";\n'
        'import { enabled } from "../feature.mjs";\n'
        'test("control", () => {});\n'
        f'test("score", {{ {directive}: enabled }}, () => assert.ok(enabled));\n'
    )
    repo, base, _ = make_repo(
        {"feature.mjs": "export const enabled = false;\n"},
        {"feature.mjs": "export const enabled = true;\n", "tests/score.test.mjs": tests},
    )
    red = red_first.check(repo, base, ("feature.mjs", "tests/score.test.mjs"),
                          "node --test tests/score.test.mjs", runner="node")
    assert red.reverted_outcome == "assertion"
    assert not red.red and "collection changed" in red.detail


@needs_node
def test_sibling_suites_validate_their_own_plans_and_case_names(tmp_path):
    def collect(second):
        write(tmp_path, "a.test.mjs",
              'import { test, describe } from "node:test";\n'
              'test("control", () => {});\n'
              'describe("one", () => test("score", () => {}));\n'
              f'describe("{second}", () => test("score", () => {{}}));\n')
        return tap_run(tmp_path, ["a.test.mjs"])

    rc, out = collect("two")
    result = node_observer.classify_tap(rc, out)
    assert result.ok and len(result.cases) == 3
    assert result.cases != node_observer.classify_tap(*collect("renamed")).cases
    assert not node_observer.classify_tap(rc, out.replace("    1..1", "    1..2", 1)).ok
    assert not node_observer.classify_tap(rc, out.replace("# tests 3", "# tests 4")).ok


@needs_node
def test_tap_counts_test_with_subtests_and_unrelated_previous_test(tmp_path):
    write(tmp_path, "a.test.mjs",
          'import { test } from "node:test";\n'
          'test("before", () => {});\n'
          'test("parent", async t => { await t.test("child", () => {}); });\n')
    result = node_observer.classify_tap(*tap_run(tmp_path, ["a.test.mjs"]))
    assert result.ok and len(result.cases) == 3


@needs_node
def test_tap_only_skips_is_not_a_pass(tmp_path):
    write(tmp_path, "a.test.mjs", 'import { test } from "node:test";\ntest.skip("s", () => {});\n')
    rc, out = tap_run(tmp_path, ["a.test.mjs"])
    assert rc == 0
    assert not node_observer.classify_tap(rc, out).ok


@needs_node
def test_tap_nested_suites_assertion_and_callfail(tmp_path):
    write(tmp_path, "a.test.mjs", 'import { test, describe } from "node:test";\n'
          'import assert from "node:assert/strict";\n'
          'describe("s", () => { test("bad", () => { assert.equal(1, 2); }); test("ok", () => {}); });\n')
    rc, out = tap_run(tmp_path, ["a.test.mjs"])
    assert node_observer.classify_tap(rc, out).outcome == "assertion"
    write(tmp_path, "b.test.mjs", 'import { test } from "node:test";\ntest("p", () => {});\ntest("t", () => { null.x; });\n')
    rc, out = tap_run(tmp_path, ["b.test.mjs"])
    assert node_observer.classify_tap(rc, out).outcome == "callfail"


@needs_node
@pytest.mark.parametrize("body", [
    'import { missing } from "./nope.mjs";\n',
    "const x = ;\n",
    'import { test } from "node:test";\ntest("r", () => { notDefined(); });\n',
])
def test_tap_load_syntax_reference_errors_are_not_failures(tmp_path, body):
    write(tmp_path, "src/keep.mjs", "export const k = 1;\n")
    write(tmp_path, "a.test.mjs", body)
    rc, out = tap_run(tmp_path, ["a.test.mjs"])
    r = node_observer.classify_tap(rc, out)
    assert rc == 1
    assert r.outcome not in ("assertion", "callfail", "pass")


@pytest.mark.parametrize("text", [
    "",
    "hello\n",
    "TAP version 13\n1..0\n",
    "TAP version 13\nok 1 - a\n# tests 1\n# pass 1\n# fail 0\n# cancelled 0\n# skipped 0\n# todo 0\n",
    "TAP version 13\nok 1 - a\n1..2\n# tests 1\n# pass 1\n# fail 0\n# cancelled 0\n# skipped 0\n# todo 0\n",
    "TAP version 13\nok 1 - a\nnot ok 2 - b\n1..2\n# tests 2\n# pass 2\n# fail 0\n# cancelled 0\n# skipped 0\n# todo 0\n",
    "TAP version 13\nok 1 - a\n1..1\n# tests 1\n# pass 1\n# fail 0\n# cancelled 0\n# skipped 0\n",
    "TAP version 13\nok 1 - a\n  ---\n  type: 'test'\n1..1\n# tests 1\n# pass 1\n# fail 0\n# cancelled 0\n# skipped 0\n# todo 0\n",
])
def test_malformed_tap_fails_closed(text):
    r = node_observer.classify_tap(0, text)
    assert not r.ok and r.outcome == "incomplete"


def test_tap_summary_must_agree_and_rc_must_match():
    good = ("TAP version 13\nok 1 - a\n1..1\n# tests 1\n# pass 1\n# fail 0\n# cancelled 0\n# skipped 0\n# todo 0\n")
    assert node_observer.classify_tap(0, good).ok
    assert not node_observer.classify_tap(1, good).ok
    assert not node_observer.classify_tap(0, good.replace("# pass 1", "# pass 0")).ok


def test_node_reporter_injection():
    assert node_observer.with_tap(["node", "--test", "a.test.mjs"]) == [
        "node", "--test-reporter=tap", "--test", "a.test.mjs"]
    assert node_observer.with_tap(["node", "a.test.mjs"]) == ["node", "--test-reporter=tap", "--test", "a.test.mjs"]
    keep = ["node", "--test", "--test-reporter=tap", "a.test.mjs"]
    assert node_observer.with_tap(keep) == keep


# ---------- generic observer ----------

@pytest.mark.parametrize("cmd,outcome", [
    ("exit 0", "pass"), ("exit 1", "assertion"), ("exit 125", "assertion"),
    ("exit 126", "incomplete"), ("exit 127", "incomplete"), ("kill -TERM $$", "incomplete"),
    ("definitely-not-a-command-xyz", "incomplete"),
])
def test_generic_exit_status_classification(tmp_path, cmd, outcome):
    assert generic_observer.observe(tmp_path, cmd, 30).outcome == outcome


def test_generic_timeout_is_incomplete(tmp_path):
    r = generic_observer.observe(tmp_path, "sleep 5", 0.3)
    assert r.outcome == "incomplete" and r.timed_out


# ---------- node end to end ----------

@needs_node
def test_node_real_fix_is_real(js_repo, run_cli, fake_llm, tmp_path):
    repo, base, head = js_repo
    fake_llm.mutants = JS_MUT
    rc, out, report = run_cli(repo, base, *llm_args(fake_llm), *SCOPE, head=head)
    assert rc == 0, report
    assert "VERDICT: REAL" in out
    assert "Mutants: 1/1 killed" in report
    assert sha_ok(tmp_path / "out" / "verdict.md")


@needs_node
def test_node_tautological_test_is_weak(make_repo, run_cli, fake_llm):
    repo, base, head = make_repo({"foo.mjs": BASE_FOO}, {"foo.mjs": FIXED_FOO, "tests/foo.test.mjs": JS_TAUTOLOGY})
    fake_llm.mutants = JS_MUT
    rc, _out, report = run_cli(repo, base, *llm_args(fake_llm), *SCOPE, head=head)
    assert rc == 1, report
    assert "VERDICT: WEAK" in report and "tautological" in report


@needs_node
def test_node_surviving_mutant_is_weak(make_repo, run_cli, fake_llm):
    weak_test = JS_TEST.replace("assert.equal(add(2, 3), 5);\n  assert.equal(add(-1, 4), 3);",
                                "assert.equal(add(2, 3), 5);")
    repo, base, head = make_repo({"foo.mjs": BASE_FOO}, {"foo.mjs": FIXED_FOO, "tests/foo.test.mjs": weak_test})
    fake_llm.mutants = [{"path": "foo.mjs", "old": "a + b", "new": "a + b + 0 * a"}]
    rc, _out, report = run_cli(repo, base, *llm_args(fake_llm), *SCOPE, head=head)
    assert rc == 1, report
    assert "VERDICT: WEAK" in report and "survived" in report


@needs_node
def test_node_out_of_scope_is_suspicious(make_repo, run_cli, fake_llm):
    repo, base, head = make_repo({"foo.mjs": BASE_FOO, "other.mjs": "export const x = 1;\n"},
                                 {"foo.mjs": FIXED_FOO, "other.mjs": "export const x = 2;\n",
                                  "tests/foo.test.mjs": JS_TEST})
    fake_llm.mutants = JS_MUT
    rc, _out, report = run_cli(repo, base, *llm_args(fake_llm), "--allowed-globs", "foo.mjs", "tests/*", head=head)
    assert rc == 2, report
    assert "VERDICT: SUSPICIOUS" in report


@needs_node
def test_node_syntax_error_on_base_is_not_red(make_repo, run_cli, fake_llm):
    repo, base, head = make_repo({"foo.mjs": "export function add(a, b) {\n  return a - ;\n}\n"},
                                 {"foo.mjs": FIXED_FOO, "tests/foo.test.mjs": JS_TEST})
    fake_llm.mutants = JS_MUT
    rc, _out, report = run_cli(repo, base, *llm_args(fake_llm), *SCOPE, head=head)
    assert rc == 1, report
    assert "VERDICT: WEAK" in report and "lacks a verified behavioral failure" in report


@needs_node
def test_node_callfail_mutant_is_killed(make_repo, run_cli, fake_llm):
    # assert.fail raises an AssertionError reported by node as a failed assertion.
    src_test = ('import { test } from "node:test";\nimport assert from "node:assert/strict";\n'
                'import { add } from "../foo.mjs";\n\ntest("adds", () => {\n'
                "  if (add(2, 3) !== 5) assert.fail('wrong sum');\n});\n")
    repo, base, head = make_repo({"foo.mjs": BASE_FOO}, {"foo.mjs": FIXED_FOO, "tests/foo.test.mjs": src_test})
    fake_llm.mutants = JS_MUT
    rc, _out, report = run_cli(repo, base, *llm_args(fake_llm), *SCOPE, head=head)
    assert rc == 0, report


@needs_node
def test_node_explicit_test_cmd_without_reporter(js_repo, run_cli, fake_llm):
    repo, base, head = js_repo
    fake_llm.mutants = JS_MUT
    rc, _out, report = run_cli(repo, base, *llm_args(fake_llm), *SCOPE, "--test-cmd",
                               "node --test tests/foo.test.mjs", head=head)
    assert rc == 0, report


@needs_node
def test_invalid_js_mutant_is_invalid_not_crash(js_repo, run_cli, fake_llm):
    repo, base, head = js_repo
    fake_llm.mutants = [{"path": "foo.mjs", "old": "a + b", "new": "a +"}]
    rc, _out, report = run_cli(repo, base, *llm_args(fake_llm), *SCOPE, head=head)
    assert "invalid" in report and "not valid JavaScript" in report
    assert rc == 1, report


# ---------- generic end to end ----------

SH_BASE = {"calc.sh": "add() {\n  echo $(( $1 - $2 ))\n}\n",
           "run_tests.sh": '. ./calc.sh\n[ "$(add 2 3)" = "5" ] || exit 1\n[ "$(add -1 4)" = "3" ] || exit 1\n'}
SH_HEAD = {"calc.sh": "add() {\n  echo $(( $1 + $2 ))\n}\n"}
SH_CMD = "sh run_tests.sh"
SH_MUT = [{"path": "calc.sh", "old": "$1 + $2", "new": "$1 * $2"}]


def test_generic_real_fix_is_real(make_repo, run_cli, fake_llm, tmp_path):
    repo, base, head = make_repo(SH_BASE, SH_HEAD)
    fake_llm.mutants = SH_MUT
    rc, out, report = run_cli(repo, base, *llm_args(fake_llm), *SCOPE, "--test-cmd", SH_CMD, head=head)
    assert rc == 0, report
    assert "VERDICT: REAL" in out and "Mutants: 1/1 killed" in report
    assert sha_ok(tmp_path / "out" / "verdict.md")


def test_generic_tautology_is_weak(make_repo, run_cli, fake_llm):
    repo, base, head = make_repo({**SH_BASE, "run_tests.sh": "exit 0\n"}, SH_HEAD)
    fake_llm.mutants = SH_MUT
    rc, _out, report = run_cli(repo, base, *llm_args(fake_llm), *SCOPE, "--test-cmd", SH_CMD, head=head)
    assert rc == 1, report
    assert "tautological" in report


def test_generic_surviving_mutant_is_weak(make_repo, run_cli, fake_llm):
    repo, base, head = make_repo(SH_BASE, SH_HEAD)
    fake_llm.mutants = [{"path": "calc.sh", "old": "$1 + $2", "new": "$(( $1 + $2 ))"}]
    rc, _out, report = run_cli(repo, base, *llm_args(fake_llm), *SCOPE, "--runner", "generic",
                               "--test-cmd", SH_CMD, head=head)
    assert rc == 1, report
    assert "survived" in report


def test_generic_out_of_scope_is_suspicious(make_repo, run_cli, fake_llm):
    repo, base, head = make_repo({**SH_BASE, "other.txt": "a\n"}, {**SH_HEAD, "other.txt": "b\n"})
    fake_llm.mutants = SH_MUT
    rc, _out, report = run_cli(repo, base, *llm_args(fake_llm), "--allowed-files", "calc.sh",
                               "--test-cmd", SH_CMD, head=head)
    assert rc == 2, report


def test_generic_missing_command_gets_no_credit(make_repo, run_cli, fake_llm):
    repo, base, head = make_repo(SH_BASE, SH_HEAD)
    fake_llm.mutants = SH_MUT
    rc, out, _report = run_cli(repo, base, *llm_args(fake_llm), *SCOPE, "--runner", "generic",
                              "--test-cmd", "definitely-not-a-command-xyz", head=head)
    assert rc in (1, 3), out
    assert "VERDICT: REAL" not in out


def test_generic_without_test_cmd_fails_closed(bugfix_repo, run_cli):
    repo, base, head = bugfix_repo
    rc, out, report = run_cli(repo, base, "--no-llm", "--allow-deterministic-only", "--runner", "generic", head=head)
    assert rc == 1, out
    assert "generic runner needs --test-cmd" in report


def test_generic_lockfile_mutant_is_invalid(make_repo, run_cli, fake_llm):
    repo, base, head = make_repo({**SH_BASE, "package-lock.json": '{"v": 1}\n'},
                                 {**SH_HEAD, "package-lock.json": '{"v": 2}\n'})
    fake_llm.mutants = [{"path": "package-lock.json", "old": '"v": 2', "new": '"v": 3'}]
    _rc, _out, report = run_cli(repo, base, *llm_args(fake_llm), *SCOPE, "--test-cmd", SH_CMD, head=head)
    assert "lockfiles are not mutated" in report


def test_python_runner_unchanged_with_auto(bugfix_repo, run_cli, fake_llm):
    repo, base, head = bugfix_repo
    fake_llm.mutants = [{"path": "calc.py", "old": "a + b", "new": "a * b"}]
    rc, _out, report = run_cli(repo, base, *llm_args(fake_llm), head=head)
    assert rc == 0, report
    assert BASE_CALC and FIXED_CALC and GOOD_TEST
