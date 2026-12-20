"""End-to-end positive and negative controls through the real CLI on throwaway repos."""
from __future__ import annotations

import hashlib
import subprocess

import pytest
from conftest import BASE_CALC, FIXED_CALC, GOOD_TEST, PY, git

DET = ("--no-llm", "--allow-deterministic-only")


# ---------- positive controls ----------

def test_real_bugfix_kills_mutant_via_ollama(bugfix_repo, run_cli, fake_llm):
    repo, base, head = bugfix_repo
    fake_llm.mutants = [{"path": "calc.py", "old": "a + b", "new": "a * b"}]
    rc, out, report = run_cli(repo, base, "--llm-url", fake_llm.url, "--llm-model", "fake",
                              "--allowed-files", "calc.py", "tests/test_calc.py", head=head)
    assert rc == 0, out
    assert "VERDICT: REAL" in report and "# Mark III verdict" in report
    assert "Mutants: 1/1 killed" in report
    assert fake_llm.requests[0][0] == "/api/chat"
    assert fake_llm.requests[0][1]["model"] == "fake"
    assert f"Head: {head}" in report and f"Base: {base}" in report


def test_real_bugfix_via_openai_compatible(bugfix_repo, run_cli, fake_llm):
    repo, base, head = bugfix_repo
    fake_llm.mutants = [{"path": "calc.py", "old": "return a + b", "new": "return a - b"}]
    rc, out, report = run_cli(repo, base, "--llm-url", fake_llm.url + "/v1", "--llm-model", "fake",
                              head=head)
    assert rc == 0, out
    assert fake_llm.requests[0][0] == "/v1/chat/completions"
    assert "LLM: auto model fake" in report


def test_report_digest_sidecar_and_determinism(bugfix_repo, run_cli, tmp_path):
    repo, base, head = bugfix_repo
    rc1, out1, first = run_cli(repo, base, *DET, head=head)
    rc2, _out2, second = run_cli(repo, base, *DET, head=head)
    assert rc1 == rc2 == 0
    assert first == second
    digest = hashlib.sha256(first.encode()).hexdigest()
    sidecar = (tmp_path / "out" / "verdict.md.sha256").read_text()
    assert sidecar == f"{digest}  verdict.md\n"
    assert f"sha256: {digest}" in out1


def test_production_exception_counts_as_red(make_repo, run_cli):
    base_src = "def safe_div(a, b):\n    return a / b\n"
    fixed = "def safe_div(a, b):\n    if b == 0:\n        return None\n    return a / b\n"
    test = "from div import safe_div\n\n\ndef test_zero():\n    assert safe_div(1, 0) is None\n"
    repo, base, head = make_repo({"div.py": base_src}, {"div.py": fixed, "tests/test_div.py": test})
    rc, out, report = run_cli(repo, base, *DET, head=head)
    assert rc == 0, out
    assert "reverted outcome production" in report


def test_patch_file_modes(bugfix_repo, run_cli, tmp_path):
    repo, base, head = bugfix_repo
    mbox = tmp_path / "fix.mbox"
    mbox.write_bytes(subprocess.run(["git", "format-patch", "--stdout", f"{base}..{head}"], cwd=repo,
                                    check=True, capture_output=True).stdout)
    plain = tmp_path / "fix.diff"
    plain.write_bytes(subprocess.run(["git", "diff", base, head], cwd=repo, check=True,
                                     capture_output=True).stdout)
    for patch in (mbox, plain):
        rc, out, report = run_cli(repo, base, "--patch", str(patch), *DET)
        assert rc == 0, out
        assert "VERDICT: REAL" in report


# ---------- negative controls ----------

def test_tautological_test_is_weak(make_repo, run_cli):
    test = "from calc import add\n\n\ndef test_add():\n    assert add(2, 2) in (0, 4)\n"
    repo, base, head = make_repo({"calc.py": BASE_CALC}, {"calc.py": FIXED_CALC, "tests/test_calc.py": test})
    rc, out, report = run_cli(repo, base, *DET, head=head)
    assert rc == 1, out
    assert "tautological" in report


@pytest.mark.parametrize("kind", ["import", "fixture"])
def test_setup_or_import_error_on_base_cannot_claim_red(make_repo, run_cli, kind):
    base_src = "def add(a, b):\n    return a + b\n"
    fixed = base_src + "\n\ndef mul(a, b):\n    return a * b\n"
    if kind == "import":
        test = "from calc import mul\n\n\ndef test_mul():\n    assert mul(2, 3) == 6\n"
    else:
        test = ("import pytest\nimport calc\n\n\n" "@pytest.fixture\ndef op():\n    return calc.mul\n\n\n"
                "def test_mul(op):\n    assert op(2, 3) == 6\n")
    repo, base, head = make_repo({"calc.py": base_src}, {"calc.py": fixed, "tests/test_calc.py": test})
    rc, out, report = run_cli(repo, base, *DET, head=head)
    assert rc in (1, 2) and "VERDICT: REAL" not in report, out
    assert rc == 1
    assert "lacks a verified behavioral failure" in report


def test_non_assert_failure_inside_test_is_not_red(make_repo, run_cli):
    # A bare raise in the test body is not an assert statement and not a production exception.
    test = ("from calc import add\n\n\ndef test_add():\n    if add(2, 3) != 5:\n"
            "        raise RuntimeError('wrong')\n")
    repo, base, head = make_repo({"calc.py": BASE_CALC}, {"calc.py": FIXED_CALC, "tests/test_calc.py": test})
    rc, out, _report = run_cli(repo, base, *DET, head=head)
    assert rc == 1, out


def test_out_of_scope_edit_is_suspicious(make_repo, run_cli):
    repo, base, head = make_repo({"calc.py": BASE_CALC, "README.md": "x\n"},
                                 {"calc.py": FIXED_CALC, "tests/test_calc.py": GOOD_TEST, "README.md": "y\n"})
    rc, out, report = run_cli(repo, base, *DET, "--allowed-files", "calc.py", "tests/test_calc.py",
                              head=head)
    assert rc == 2, out
    assert "outside the declared scope: README.md" in report
    rc, out, report = run_cli(repo, base, *DET, "--allowed-globs", "*.py", "*.md", head=head)
    assert rc == 0, out


@pytest.mark.parametrize("evidence", ["execution", "llm"])
def test_scope_veto_prevents_candidate_execution_and_llm_request(make_repo, run_cli, fake_llm, tmp_path, evidence):
    marker = tmp_path / "executed"
    test = f"from pathlib import Path\nPath({str(marker)!r}).touch()\n" + GOOD_TEST
    repo, base, head = make_repo({"calc.py": BASE_CALC},
                                 {"calc.py": FIXED_CALC, "tests/test_calc.py": test, "extra.txt": "outside"})
    fake_llm.mutants = [{"path": "calc.py", "old": "a + b", "new": "a - b"}]
    rc, out, report = run_cli(repo, base, "--llm-url", fake_llm.url, "--llm-model", "fake",
                              "--allowed-files", "calc.py", "tests/test_calc.py", head=head)
    assert rc == 2, out
    if evidence == "execution":
        assert not marker.exists(), "candidate tests executed despite scope veto"
    else:
        assert fake_llm.requests == [], "out-of-scope diff was sent to LLM"
    assert "Red-first: not run" in report and "Gate: skipped" in report
    assert "LLM: skipped (scope violation)" in report


@pytest.mark.parametrize("mutate_fix", [False, True])
def test_mutant_context_cannot_earn_credit_for_unrelated_change(make_repo, run_cli, fake_llm, mutate_fix):
    neighbor = "\n\ndef double(x):\n    return x * 2\n"
    test = GOOD_TEST + "\n\ndef test_double():\n    from calc import double\n    assert double(3) == 6\n"
    fixed = FIXED_CALC + neighbor
    repo, base, head = make_repo({"calc.py": BASE_CALC + neighbor},
                                 {"calc.py": fixed, "tests/test_calc.py": test})
    replacement = fixed.replace("a + b", "a - b") if mutate_fix else fixed.replace("x * 2", "x * 3")
    fake_llm.mutants = [{"path": "calc.py", "old": fixed, "new": replacement}]
    rc, out, report = run_cli(repo, base, "--llm-url", fake_llm.url, "--llm-model", "fake", head=head)
    if mutate_fix:
        assert rc == 0, out
        assert "Mutants: 1/1 killed" in report
    else:
        assert rc == 1, out
        assert "mutant does not touch lines the patch changed" in report
        assert "Mutants: 0/0 killed" in report


def test_surviving_mutant_is_weak(make_repo, run_cli, fake_llm):
    fixed = "def add(a, b):\n    total = a + b\n    return total\n"
    repo, base, head = make_repo({"calc.py": BASE_CALC, "tests/__init__.py": ""},
                                 {"calc.py": fixed, "tests/test_calc.py": GOOD_TEST})
    fake_llm.mutants = [{"path": "calc.py", "old": fixed, "new": fixed.replace("a + b", "b + a")},
                        {"path": "calc.py", "old": "a + b", "new": "a * b"}]
    rc, out, report = run_cli(repo, base, "--llm-url", fake_llm.url, "--llm-model", "fake", head=head)
    assert rc == 1, out
    assert "mutant m1 survived (calc.py:2)" in report
    assert "Mutants: 1/2 killed" in report


def test_only_invalid_mutants_is_weak(make_repo, run_cli, fake_llm):
    fixed = (
        "def add(a, b):\n"
        "    left = a\n"
        "    right = b\n"
        "    total = left + right\n"
        "    return total\n"
    )
    repo, base, head = make_repo({"calc.py": BASE_CALC, "tests/__init__.py": ""},
                                 {"calc.py": fixed, "tests/test_calc.py": GOOD_TEST})
    fake_llm.mutants = [
        {"path": "tests/test_calc.py", "old": "== 5", "new": "== 6"},       # test file
        {"path": "other.py", "old": "x", "new": "y"},                      # not in patch
        {"path": "calc.py", "old": "left + right", "new": "left +"},       # syntax error
        {"path": "calc.py", "old": "left + right", "new": "left  +  right"},  # whitespace only
    ]
    rc, out, report = run_cli(repo, base, "--llm-url", fake_llm.url, "--llm-model", "fake", head=head)
    assert rc == 1, out
    assert "no admissible mutant was run" in report
    assert "3 invalid, 1 trivial" in report


def test_failing_gate_is_weak(bugfix_repo, run_cli):
    repo, base, head = bugfix_repo
    rc, out, report = run_cli(repo, base, *DET, "--gate-cmd", "exit 1", head=head)
    assert rc == 1, out
    assert "gate did not pass: gate failed (rc=1)" in report


def test_baseline_count_drop_is_weak(bugfix_repo, run_cli):
    repo, base, head = bugfix_repo
    rc, out, report = run_cli(repo, base, *DET, "--baseline-count", "5", head=head)
    assert rc == 1, out
    assert "1 passed, below the baseline of 5" in report
    rc, out, report = run_cli(repo, base, *DET, "--baseline-count", "1", head=head)
    assert rc == 0, out


def test_gate_runs_full_suite_not_only_targeted(make_repo, run_cli):
    other = "def test_other():\n    assert 1 == 2\n"
    repo, base, head = make_repo({"calc.py": BASE_CALC, "tests/test_other.py": other},
                                 {"calc.py": FIXED_CALC, "tests/test_calc.py": GOOD_TEST})
    rc, out, report = run_cli(repo, base, *DET, head=head)
    assert rc == 1, out
    assert "Gate: FAIL" in report


def test_no_llm_without_opt_in_is_suspicious(bugfix_repo, run_cli):
    repo, base, head = bugfix_repo
    rc, out, report = run_cli(repo, base, "--no-llm", head=head)
    assert rc == 2, out
    assert "no mutation review" in report


def test_unreachable_llm_is_suspicious_unless_deterministic(bugfix_repo, run_cli):
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    url = f"http://127.0.0.1:{port}"
    repo, base, head = bugfix_repo
    rc, out, report = run_cli(repo, base, "--llm-url", url, "--llm-model", "m", "--llm-timeout", "5", head=head)
    assert rc == 2 and "llm_transport" in report, out
    rc, out, report = run_cli(repo, base, "--llm-url", url, "--llm-model", "m", "--llm-timeout", "5",
                              "--allow-deterministic-only", head=head)
    assert rc == 0, out


def test_test_only_patch_is_weak(make_repo, run_cli):
    repo, base, head = make_repo({"calc.py": FIXED_CALC}, {"tests/test_calc.py": GOOD_TEST})
    rc, out, report = run_cli(repo, base, *DET, head=head)
    assert rc == 1, out
    assert "no production file in the patch" in report


def test_failing_patched_tests_are_weak(make_repo, run_cli):
    bad = "def add(a, b):\n    return a + b + 1\n"
    repo, base, head = make_repo({"calc.py": BASE_CALC}, {"calc.py": bad, "tests/test_calc.py": GOOD_TEST})
    rc, out, report = run_cli(repo, base, *DET, "--no-gate", head=head)
    assert rc == 1, out
    assert "did not complete cleanly on the patched tree" in report


def test_unsupported_runner_gets_no_credit(bugfix_repo, run_cli):
    repo, base, head = bugfix_repo
    rc, out, _report = run_cli(repo, base, *DET, "--test-cmd", "make test", head=head)
    assert rc == 1, out


# ---------- infrastructure / input errors (exit 3) ----------

def test_bad_base_is_error(bugfix_repo, run_cli):
    repo, _base, head = bugfix_repo
    rc, out, report = run_cli(repo, "0" * 40, *DET, head=head)
    assert rc == 3, out
    assert "VERDICT: ERROR" in report


def test_not_a_repo_is_error(tmp_path, run_cli):
    empty = tmp_path / "empty"
    empty.mkdir()
    rc, out, _report = run_cli(empty, "main", *DET)
    assert rc == 3, out


def test_patch_that_does_not_apply_is_error(bugfix_repo, run_cli, tmp_path):
    repo, base, _head = bugfix_repo
    bad = tmp_path / "bad.diff"
    bad.write_text("--- a/nope.py\n+++ b/nope.py\n@@ -1 +1 @@\n-x\n+y\n")
    rc, out, _report = run_cli(repo, base, "--patch", str(bad), *DET)
    assert rc == 3, out


def test_usage_error_is_exit_3(capsys):
    from mark_skeptic import cli
    with pytest.raises(SystemExit) as exc:
        cli.main(["--head", "HEAD"])
    assert exc.value.code == 3


def test_source_repo_is_never_modified(bugfix_repo, run_cli, fake_llm):
    repo, base, head = bugfix_repo
    before = (git(repo, "rev-parse", "HEAD"), git(repo, "status", "--porcelain"), git(repo, "remote"))
    fake_llm.mutants = [{"path": "calc.py", "old": "a + b", "new": "a * b"}]
    run_cli(repo, base, "--llm-url", fake_llm.url, "--llm-model", "fake", head=head)
    assert (git(repo, "rev-parse", "HEAD"), git(repo, "status", "--porcelain"), git(repo, "remote")) == before


def test_head_tree_binding_detects_mismatch(bugfix_repo, run_cli, monkeypatch):
    from mark_skeptic import sandbox
    repo, base, head = bugfix_repo
    real = sandbox.git

    def lying_git(work, *args, **kw):
        p = real(work, *args, **kw)
        if args[:1] == ("rev-parse",) and args[1].endswith("^{tree}") and args[1].startswith(head):
            return type(p)(0, "f" * 40 + "\n")
        return p

    monkeypatch.setattr(sandbox, "git", lying_git)
    rc, out, report = run_cli(repo, base, *DET, head=head)
    assert rc == 2, out
    assert "applied tree" in report


def test_python_entry_point_help():
    p = subprocess.run([*PY.split(), "-m", "mark_skeptic", "--help"], capture_output=True, text=True, check=False,
                       env={**__import__("os").environ, "PYTHONPATH": "src"},
                       cwd=__import__("pathlib").Path(__file__).resolve().parents[1])
    assert p.returncode == 0
    assert "Mark III" in p.stdout and "exit codes: 0 REAL, 1 WEAK, 2 SUSPICIOUS, 3" in p.stdout
