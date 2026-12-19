"""Mutant proposals see only the changed production diff, so retries that add tests keep the prompt stable."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from conftest import BASE_CALC, FIXED_CALC, GOOD_TEST, git

from mark_skeptic import llm, mutants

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
JS_TEST_EXTRA = JS_TEST + '\ntest("adds zero", () => {\n  assert.equal(add(0, 0), 0);\n});\n'
PY_TEST_EXTRA = GOOD_TEST + "\n\ndef test_add_zero():\n    assert add(0, 0) == 0\n"
PY_MUT = [{"path": "calc.py", "old": "a + b", "new": "a * b"}]
JS_MUT = [{"path": "foo.mjs", "old": "a + b", "new": "a * b"}]
LLM = "--llm-model"


def write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def make(tmp_path: Path, name: str, base: dict[str, str], head: dict[str, str]):
    repo = tmp_path / name
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Test Author")
    git(repo, "config", "user.email", "author@example.invalid")
    git(repo, "config", "commit.gpgsign", "false")
    write(repo, base)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "base")
    base_sha = git(repo, "rev-parse", "HEAD")
    write(repo, head)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "candidate")
    return repo, base_sha, git(repo, "rev-parse", "HEAD")


def prompts(fake_llm) -> list[str]:
    return [body["messages"][0]["content"] for _path, body in fake_llm.requests]


def diff_of(prompt: str) -> str:
    _, sep, diff = prompt.partition("\n\nDIFF:\n")
    assert sep
    return diff


# ---------- prompt stability ----------

def test_python_retry_with_added_test_sends_byte_identical_prompt(tmp_path, run_cli, fake_llm):
    fake_llm.mutants = PY_MUT
    r1 = make(tmp_path, "retry1", {"calc.py": BASE_CALC},
              {"calc.py": FIXED_CALC, "tests/test_calc.py": GOOD_TEST})
    r2 = make(tmp_path, "retry2", {"calc.py": BASE_CALC},
              {"calc.py": FIXED_CALC, "tests/test_calc.py": PY_TEST_EXTRA,
               "tests/test_more.py": "from calc import add\n\n\ndef test_more():\n    assert add(1, 1) == 2\n"})
    for repo, base, head in (r1, r2):
        rc, out, _ = run_cli(repo, base, "--llm-url", fake_llm.url, LLM, "fake",
                             "--allowed-globs", "*", head=head)
        assert rc == 0, out
    p1, p2 = prompts(fake_llm)
    assert p1.encode() == p2.encode()
    for p in (p1, p2):
        d = diff_of(p)
        assert "calc.py" in d and "a + b" in d
        assert "test_calc" not in d and "test_more" not in d and "tests/" not in d
        assert "def test_" not in d


@needs_node
def test_node_retry_with_added_test_sends_byte_identical_prompt(tmp_path, run_cli, fake_llm):
    fake_llm.mutants = JS_MUT
    r1 = make(tmp_path, "js1", {"foo.mjs": BASE_FOO},
              {"foo.mjs": FIXED_FOO, "tests/foo.test.mjs": JS_TEST})
    r2 = make(tmp_path, "js2", {"foo.mjs": BASE_FOO},
              {"foo.mjs": FIXED_FOO, "tests/foo.test.mjs": JS_TEST_EXTRA})
    for repo, base, head in (r1, r2):
        rc, out, _ = run_cli(repo, base, "--llm-url", fake_llm.url, LLM, "fake",
                             "--allowed-globs", "*", head=head)
        assert rc == 0, out
    p1, p2 = prompts(fake_llm)
    assert p1.encode() == p2.encode()
    for p in (p1, p2):
        d = diff_of(p)
        assert "foo.mjs" in d and "a + b" in d
        assert "foo.test.mjs" not in d and "node:test" not in d


def test_generic_retry_prompt_excludes_language_tests(tmp_path, run_cli, fake_llm):
    base_sh = "add() {\n  echo $(( $1 - $2 ))\n}\n"
    fixed_sh = "add() {\n  echo $(( $1 + $2 ))\n}\n"
    t1 = '. ./calc.sh\n[ "$(add 2 3)" = "5" ] || exit 1\n[ "$(add -1 4)" = "3" ] || exit 1\n'
    t2 = t1 + '[ "$(add 0 0)" = "0" ] || exit 1\n'
    cmd = "sh tests/run_tests.sh"
    fake_llm.mutants = [{"path": "calc.sh", "old": "$1 + $2", "new": "$1 * $2"}]
    r1 = make(tmp_path, "sh1", {"calc.sh": base_sh}, {"calc.sh": fixed_sh, "tests/run_tests.sh": t1})
    r2 = make(tmp_path, "sh2", {"calc.sh": base_sh},
              {"calc.sh": fixed_sh, "tests/run_tests.sh": t2, "check_test.go": "package x\n"})
    for repo, base, head in (r1, r2):
        rc, out, _ = run_cli(repo, base, "--llm-url", fake_llm.url, LLM, "fake", "--allowed-globs", "*",
                             "--test-cmd", cmd, head=head)
        assert rc == 0, out
    p1, p2 = prompts(fake_llm)
    assert p1.encode() == p2.encode()
    assert "calc.sh" in diff_of(p1)
    assert "run_tests" not in diff_of(p1) and "check_test.go" not in diff_of(p1)


def test_production_only_prompt_matches_git_production_diff(tmp_path, run_cli, fake_llm):
    fake_llm.mutants = PY_MUT
    repo, base, head = make(tmp_path, "exact", {"calc.py": BASE_CALC},
                            {"calc.py": FIXED_CALC, "tests/test_calc.py": GOOD_TEST})
    rc, out, _ = run_cli(repo, base, "--llm-url", fake_llm.url, LLM, "fake", head=head)
    assert rc == 0, out
    want = subprocess.run(["git", "diff", "--no-renames", "--no-ext-diff", base, head, "--", "calc.py"],
                          cwd=repo, check=True, capture_output=True, text=True).stdout
    assert diff_of(prompts(fake_llm)[0]) == want[: llm.MAX_DIFF_CHARS]


# ---------- deterministic seed ----------

def test_ollama_payload_has_temperature_and_seed_zero(fake_llm):
    llm.propose_mutants("D", fake_llm.url, "m")
    _path, body = fake_llm.requests[0]
    assert body["options"] == {"temperature": 0, "seed": 0}


def test_openai_payload_has_temperature_and_seed_zero(fake_llm):
    llm.propose_mutants("D", fake_llm.url + "/v1", "m")
    path, body = fake_llm.requests[0]
    assert path == "/v1/chat/completions"
    assert body["temperature"] == 0 and body["seed"] == 0


# ---------- test-only diff fails closed ----------

def test_test_only_diff_with_llm_fails_closed_without_crash(tmp_path, run_cli, fake_llm):
    fake_llm.mutants = PY_MUT
    repo, base, head = make(tmp_path, "testonly", {"calc.py": FIXED_CALC},
                            {"tests/test_calc.py": GOOD_TEST})
    rc, out, report = run_cli(repo, base, "--llm-url", fake_llm.url, LLM, "fake",
                             "--allowed-globs", "*", head=head)
    assert rc == 1, out
    assert "VERDICT: WEAK" in out
    assert "no production file in the patch" in report
    assert "Traceback" not in out


def test_production_diff_helper_empty_for_test_only(tmp_path):
    repo, base, _head = make(tmp_path, "helper", {"calc.py": FIXED_CALC},
                             {"tests/test_calc.py": GOOD_TEST})
    assert mutants.production_diff(repo, base, ("tests/test_calc.py",), "pytest") == ""
    assert mutants.production_diff(repo, base, (), "node") == ""


# ---------- existing mutant execution still works end to end ----------

def test_python_mutant_killed_end_to_end(tmp_path, run_cli, fake_llm):
    fake_llm.mutants = PY_MUT
    repo, base, head = make(tmp_path, "pye2e", {"calc.py": BASE_CALC},
                            {"calc.py": FIXED_CALC, "tests/test_calc.py": GOOD_TEST})
    rc, out, report = run_cli(repo, base, "--llm-url", fake_llm.url, LLM, "fake", head=head)
    assert rc == 0, out
    assert "VERDICT: REAL" in out and "Mutants: 1/1 killed" in report


@needs_node
def test_node_mutant_killed_end_to_end(tmp_path, run_cli, fake_llm):
    fake_llm.mutants = JS_MUT
    repo, base, head = make(tmp_path, "jse2e", {"foo.mjs": BASE_FOO},
                            {"foo.mjs": FIXED_FOO, "tests/foo.test.mjs": JS_TEST})
    rc, out, report = run_cli(repo, base, "--llm-url", fake_llm.url, LLM, "fake",
                             "--allowed-globs", "*", head=head)
    assert rc == 0, out
    assert "VERDICT: REAL" in out and "Mutants: 1/1 killed" in report
    side = tmp_path / "out" / "verdict.md.sha256"
    assert side.exists()
