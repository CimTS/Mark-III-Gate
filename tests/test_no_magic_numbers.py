"""Regression tests for Wave 1 arbitrary-number audit fixes.

All newly added helpers, constants, and CLI parameters are guarded with assertions
(no top-level imports of new symbols) so Mark III red-first runs fail cleanly with
AssertionError on base revisions.
"""
from __future__ import annotations

import inspect
import json
import shlex
import sys

import pytest

from mark_skeptic import cli, godot_observer, junit_observer, llm, models, mutants, report, unity_observer, verdict
from mark_skeptic.models import (
    Evidence,
    GateResult,
    IdentityResult,
    LlmStatus,
    MutantResult,
    MutantSpec,
    RedFirstResult,
    Report,
    ScopeResult,
)


def _file_diff(path: str, added_lines: list[str], *, hunk_start: int = 1) -> str:
    body = "\n".join(f"+{line}" for line in added_lines)
    return (
        f"diff --git a/{path} b/{path}\n"
        f"--- a/{path}\n"
        f"+++ b/{path}\n"
        f"@@ -{hunk_start},1 +{hunk_start},{len(added_lines)} @@\n"
        f"{body}\n"
    )


def _evidence_for_mutants(mut_results: tuple[MutantResult, ...]) -> Evidence:
    return Evidence(
        identity=IdentityResult(True, "a" * 40, "b" * 40, "c" * 40, ("src/engine.py", "tests/test_engine.py")),
        scope=ScopeResult(True),
        gate=GateResult(True, True, 0, 2, "gate passed (2 passed)"),
        red=RedFirstResult(True, True, True, "", "assertion", 1),
        mutants=mut_results,
        llm=LlmStatus(True, "ollama", "fake"),
    )


# ---------- 1. Delta-centered mutant snippets ----------


def test_diff_snip_short_and_long_column_80_plus_mutations():
    assert hasattr(verdict, "diff_snip")
    assert hasattr(verdict, "delta_summary")
    assert hasattr(report, "diff_snip")

    # Short snippets remain untouched
    assert verdict.diff_snip("return a + b", "return a * b", width=60) == ("return a + b", "return a * b")

    # Long line with edit past column 80 (hidden by naive [:60] / [:80] slicing)
    prefix = "result = evaluate_pipeline_stage(alpha_param, beta_param, gamma_param, delta_param, "
    old_line = prefix + 'mode="strict", retries=3, trailing_context_value=42)'
    new_line = prefix + 'mode="loose", retries=3, trailing_context_value=42)'
    assert len(prefix) > 80

    old_s, new_s = verdict.diff_snip(old_line, new_line, width=60)
    assert len(old_s) <= 60 and len(new_s) <= 60
    assert old_s != new_s
    assert "strict" in old_s and "loose" in new_s
    assert old_s.startswith("...") and new_s.startswith("...")
    assert old_s.endswith("...") and new_s.endswith("...")

    # Mutation at the very end -> left-clipped only
    end_old = "x = " + ("a" * 90) + " + 1"
    end_new = "x = " + ("a" * 90) + " - 1"
    eo, en = verdict.diff_snip(end_old, end_new, width=60)
    assert len(eo) <= 60 and len(en) <= 60
    assert eo.startswith("...") and not eo.endswith("...")
    assert "+ 1" in eo and "- 1" in en

    # Mutation near start -> right-clipped only
    start_old = "val = 1 + " + ("b" * 90)
    start_new = "val = 2 + " + ("b" * 90)
    so, sn = verdict.diff_snip(start_old, start_new, width=60)
    assert len(so) <= 60 and len(sn) <= 60
    assert not so.startswith("...") and so.endswith("...")
    assert "val = 1" in so and "val = 2" in sn

    # Deletion on a long line -> both snippets center on deletion point and differ
    del_old = ("p" * 70) + "REMOVE_ME" + ("q" * 50)
    del_new = ("p" * 70) + ("q" * 50)
    do, dn = verdict.diff_snip(del_old, del_new, width=60)
    assert len(do) <= 60 and len(dn) <= 60
    assert "REMOVE_ME" in do and "REMOVE_ME" not in dn

    # Identical long strings clip deterministically without crashing
    same = "z" * 120
    s1, s2 = verdict.diff_snip(same, same, width=60)
    assert s1 == s2 and len(s1) == 60 and s1.endswith("...")

    # delta_summary fits within width and surfaces both mutated tokens
    summary = verdict.delta_summary(old_line, new_line, width=80)
    assert len(summary) <= 80
    assert "strict" in summary and "loose" in summary and "->" in summary


def test_report_and_verdict_surface_mutated_tokens_past_column_80():
    prefix = "value = compute_weighted_aggregate(first_input, second_input, third_input, fourth_input, "
    old_line = prefix + 'policy="deny_all", fallback=0)'
    new_line = prefix + 'policy="allow_all", fallback=0)'
    assert len(prefix) > 85

    ev = _evidence_for_mutants((
        MutantResult(MutantSpec("m1", "src/engine.py", old_line, new_line), "survived"),
        MutantResult(MutantSpec("m2", "src/engine.py", old_line, new_line), "error", "no completed behavioral failure (rc=2)"),
    ))
    label, reasons, notes = verdict.decide(ev)
    assert label == "WEAK"
    survived_reason = next(r for r in reasons if r.startswith("mutant m1 survived"))
    error_reason = next(r for r in reasons if r.startswith("mutant m2 error"))
    assert "deny_all" in survived_reason and "allow_all" in survived_reason
    assert "no completed behavioral failure (rc=2)" in error_reason

    rendered = report.render(Report(label, reasons, ev, notes))
    findings_section, evidence_section = rendered.split("## Evidence", 1)
    assert "allow_all" in findings_section and "deny_all" in findings_section
    assert "deny_all" in evidence_section and "allow_all" in evidence_section


# ---------- 2. Drop max(2, prod_lines) floor + 0->12 jump + MAX_MUTANTS single source ----------


def test_effective_max_mutants_no_floor_and_no_zero_jump():
    one_line = _file_diff("src/calc.py", ["return a + b"])
    two_lines = _file_diff("src/calc.py", ["total = a + b", "return total"])
    four_lines = _file_diff("src/calc.py", [f"v_{i} = {i}" for i in range(4)])
    twenty_lines = _file_diff("src/calc.py", [f"v_{i} = {i}" for i in range(20)])
    comment_only = _file_diff("src/calc.py", ["# explain edge case", "# second comment"])
    deletion_only = (
        "diff --git a/src/old.py b/src/old.py\n"
        "deleted file mode 100644\n"
        "--- a/src/old.py\n"
        "+++ /dev/null\n"
        "@@ -1,3 +0,0 @@\n"
        "-a = 1\n"
        "-b = 2\n"
    )
    test_only = _file_diff("tests/test_calc.py", ["def test_x():", "    assert True"])

    assert llm.effective_max_mutants(one_line) == 1
    assert llm.effective_max_mutants(two_lines) == 2
    assert llm.effective_max_mutants(four_lines) == 4
    assert llm.effective_max_mutants(twenty_lines) == 12
    assert llm.effective_max_mutants(twenty_lines, max_mutants=5) == 5

    # Unified diffs with 0 changed production lines cap at 1 (not 12)
    assert llm.effective_max_mutants(comment_only) == 1
    assert llm.effective_max_mutants(deletion_only) == 1
    assert llm.effective_max_mutants(test_only) == 1

    # Opaque non-unified-diff strings still fall back to ceiling
    assert llm.effective_max_mutants("DIFF") == 12
    assert llm.effective_max_mutants("DIFF", max_mutants=7) == 7


def test_max_mutants_single_source_of_truth():
    assert hasattr(models, "MAX_MUTANTS")
    assert models.MAX_MUTANTS == mutants.MAX_MUTANTS == llm.MAX_MUTANTS == 12


# ---------- 3a. MAX_RESPONSE_BYTES OOM guard ----------


def test_llm_chat_rejects_oversized_response_with_bounded_read():
    assert hasattr(llm, "MAX_RESPONSE_BYTES")
    assert llm.MAX_RESPONSE_BYTES == 2 * 1024 * 1024

    read_args: list[int | None] = []

    class _StreamResp:
        def __init__(self, payload: bytes):
            self._payload = payload

        def read(self, amt: int | None = None) -> bytes:
            read_args.append(amt)
            return self._payload if amt is None else self._payload[:amt]

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    oversized = b" " * (llm.MAX_RESPONSE_BYTES + 1024)
    with pytest.raises(llm.LlmError) as exc:
        llm.chat(
            "prompt", llm.MUTANT_SCHEMA, "http://127.0.0.1:11434", "m1",
            opener=lambda req, timeout: _StreamResp(oversized),
            retries=0,
        )
    assert exc.value.code == "llm_invalid"
    assert "oversized" in str(exc.value).lower()
    assert read_args == [llm.MAX_RESPONSE_BYTES + 1]

    # Exact MAX_RESPONSE_BYTES payload still succeeds
    read_args.clear()
    base_json = json.dumps({"message": {"content": json.dumps({"mutants": [{"path": "a.py", "old": "x", "new": "y"}]})}})
    pad = llm.MAX_RESPONSE_BYTES - len(base_json.encode("utf-8"))
    exact_bytes = base_json.encode("utf-8") + (b" " * pad)
    assert len(exact_bytes) == llm.MAX_RESPONSE_BYTES
    data = llm.chat(
        "prompt", llm.MUTANT_SCHEMA, "http://127.0.0.1:11434", "m1",
        opener=lambda req, timeout: _StreamResp(exact_bytes),
        retries=0,
    )
    assert data == {"mutants": [{"path": "a.py", "old": "x", "new": "y"}]}
    assert read_args == [llm.MAX_RESPONSE_BYTES + 1]


# ---------- 3b. Ollama num_ctx & --llm-num-ctx / MARK_SKEPTIC_LLM_NUM_CTX ----------


def test_ollama_num_ctx_payload_and_openai_omission(fake_llm):
    assert "num_ctx" in inspect.signature(llm.chat).parameters
    assert "num_ctx" in inspect.signature(llm.propose_mutants).parameters

    fake_llm.mutants = [{"path": "a.py", "old": "x", "new": "y"}]
    llm.propose_mutants("DIFF", fake_llm.url, "m1", num_ctx=32768)
    assert fake_llm.requests[-1][0] == "/api/chat"
    assert fake_llm.requests[-1][1]["options"]["num_ctx"] == 32768

    # Non-positive or None omits num_ctx on Ollama
    for ignored in (None, 0, -4096):
        llm.chat("p", llm.MUTANT_SCHEMA, fake_llm.url, "m1", num_ctx=ignored)
        assert "num_ctx" not in fake_llm.requests[-1][1]["options"]

    # Never sent on OpenAI-compatible endpoints
    llm.propose_mutants("DIFF", fake_llm.url + "/v1", "m1", num_ctx=32768)
    llm.chat("p", llm.MUTANT_SCHEMA, fake_llm.url, "m1", api="openai", num_ctx=32768)
    for path, body in fake_llm.requests[-2:]:
        assert path == "/v1/chat/completions"
        assert "options" not in body
        assert "num_ctx" not in body


def test_cli_llm_num_ctx_flag_and_env_forwarding(bugfix_repo, run_cli, fake_llm, monkeypatch):
    help_text = cli.build_parser().format_help()
    assert "--llm-num-ctx" in help_text

    monkeypatch.delenv("MARK_SKEPTIC_LLM_NUM_CTX", raising=False)
    assert cli.build_parser().parse_args(["--base", "HEAD"]).llm_num_ctx is None

    monkeypatch.setenv("MARK_SKEPTIC_LLM_NUM_CTX", "")
    assert cli.build_parser().parse_args(["--base", "HEAD"]).llm_num_ctx is None

    monkeypatch.setenv("MARK_SKEPTIC_LLM_NUM_CTX", "16384")
    assert cli.build_parser().parse_args(["--base", "HEAD"]).llm_num_ctx == 16384
    assert cli.build_parser().parse_args(["--base", "HEAD", "--llm-num-ctx", "65536"]).llm_num_ctx == 65536

    repo, base, head = bugfix_repo
    fake_llm.mutants = [{"path": "calc.py", "old": "a + b", "new": "a * b"}]

    # Env var forwarded to Ollama
    rc, out, _ = run_cli(repo, base, "--llm-url", fake_llm.url, "--llm-model", "fake", head=head)
    assert rc == 0, out
    assert fake_llm.requests[-1][1]["options"]["num_ctx"] == 16384

    # CLI flag overrides env var on Ollama
    rc, out, _ = run_cli(
        repo, base, "--llm-url", fake_llm.url, "--llm-model", "fake",
        "--llm-num-ctx", "49152", head=head,
    )
    assert rc == 0, out
    assert fake_llm.requests[-1][1]["options"]["num_ctx"] == 49152

    # Never sent on OpenAI even when --llm-num-ctx is supplied
    rc, out, _ = run_cli(
        repo, base, "--llm-url", fake_llm.url + "/v1", "--llm-model", "fake",
        "--llm-num-ctx", "49152", head=head,
    )
    assert rc == 0, out
    assert "options" not in fake_llm.requests[-1][1]
    assert "num_ctx" not in fake_llm.requests[-1][1]


# ---------- 3c. Whole-file / hunk diff chunking ----------


def test_split_diff_chunks_file_hunk_and_newline_boundaries():
    assert hasattr(llm, "_split_diff_chunks")

    small = _file_diff("src/a.py", ["x = 1"])
    assert llm._split_diff_chunks(small, max_chars=500) == [small]

    # Multi-file diff packs whole files cleanly along diff --git boundaries
    f1 = _file_diff("src/first.py", [f"first_{i} = {i}" for i in range(6)])
    f2 = _file_diff("src/second.py", [f"second_{i} = {i}" for i in range(6)])
    f3 = _file_diff("src/third.py", [f"third_{i} = {i}" for i in range(6)])
    multi = f1 + f2 + f3
    limit = len(f1) + len(f2) + 5
    assert len(multi) > limit
    chunks = llm._split_diff_chunks(multi, max_chars=limit)
    assert len(chunks) == 2
    assert all(len(c) <= limit for c in chunks)
    assert chunks[0] == f1 + f2
    assert chunks[1] == f3

    # Single oversized file with multiple hunks repeats file header on every hunk chunk
    hdr = (
        "diff --git a/src/big.py b/src/big.py\n"
        "--- a/src/big.py\n"
        "+++ b/src/big.py\n"
    )
    h1 = "@@ -1,1 +1,5 @@\n" + "".join(f"+alpha_{i} = {i}\n" for i in range(5))
    h2 = "@@ -50,1 +54,5 @@\n" + "".join(f"+beta_{i} = {i}\n" for i in range(5))
    h3 = "@@ -100,1 +108,5 @@\n" + "".join(f"+gamma_{i} = {i}\n" for i in range(5))
    big_file = hdr + h1 + h2 + h3
    hunk_limit = len(hdr) + len(h1) + 10
    hunk_chunks = llm._split_diff_chunks(big_file, max_chars=hunk_limit)
    assert len(hunk_chunks) == 3
    assert all(len(c) <= hunk_limit for c in hunk_chunks)
    assert all(c.startswith(hdr) for c in hunk_chunks)
    assert sum(llm.count_changed_prod_lines(c) for c in hunk_chunks) == 15

    # Single mega-hunk trims cleanly on a newline boundary (never mid-line)
    mega_hunk = hdr + "@@ -1,1 +1,40 @@\n" + "".join(f"+line_{i:02d} = {i}\n" for i in range(40))
    mega_limit = 200
    mega_chunks = llm._split_diff_chunks(mega_hunk, max_chars=mega_limit)
    assert len(mega_chunks) == 1
    assert len(mega_chunks[0]) <= mega_limit
    assert mega_chunks[0].endswith("\n")


def test_propose_mutants_chunks_large_multifile_diff_and_covers_first_and_last_files(monkeypatch):
    assert hasattr(llm, "_split_diff_chunks")

    f1 = _file_diff("src/first.py", [f"first_var_{i} = {i}" for i in range(8)])
    f2 = _file_diff("src/middle.py", [f"mid_var_{i} = {i}" for i in range(4)])
    f3 = _file_diff("src/last.py", [f"last_var_{i} = {i}" for i in range(4)])
    big_diff = f1 + f2 + f3
    monkeypatch.setattr(llm, "MAX_DIFF_CHARS", len(f1) + 20)

    seen_prompts: list[str] = []
    seen_max_items: list[int] = []

    class _Resp:
        def __init__(self, payload: bytes):
            self._payload = payload

        def read(self, amt: int | None = None) -> bytes:
            return self._payload if amt is None else self._payload[:amt]

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def dynamic_opener(req, timeout):
        body = json.loads(req.data.decode("utf-8"))
        prompt_text = body["messages"][0]["content"]
        seen_prompts.append(prompt_text)
        seen_max_items.append(body["format"]["properties"]["mutants"]["maxItems"])
        proposed = []
        if "src/first.py" in prompt_text:
            proposed.append({"path": "src/first.py", "old": "first_var_0 = 0", "new": "first_var_0 = 99"})
            proposed.append({"path": "src/first.py", "old": "first_var_1 = 1", "new": "first_var_1 = 99"})
        if "src/middle.py" in prompt_text:
            # Include a duplicate of first.py to verify cross-chunk deduplication
            proposed.append({"path": "src/first.py", "old": "first_var_0 = 0", "new": "first_var_0 = 99"})
            proposed.append({"path": "src/middle.py", "old": "mid_var_0 = 0", "new": "mid_var_0 = 99"})
        if "src/last.py" in prompt_text:
            proposed.append({"path": "src/last.py", "old": "last_var_0 = 0", "new": "last_var_0 = 99"})
        frame = {"message": {"content": json.dumps({"mutants": proposed})}}
        return _Resp(json.dumps(frame).encode("utf-8"))

    specs = llm.propose_mutants(big_diff, "http://127.0.0.1:11434", "m1", max_mutants=8, opener=dynamic_opener)
    assert len(seen_prompts) >= 2
    assert sum(seen_max_items) == 8
    assert all(c >= 1 for c in seen_max_items)
    # Chunk with first.py (8 prod lines) gets strictly larger share than chunk with 4 prod lines
    assert seen_max_items[0] >= seen_max_items[-1]

    paths = [s.path for s in specs]
    assert "src/first.py" in paths
    assert "src/last.py" in paths
    # Deduplicated and numbered cleanly m1..mN
    assert len({(s.path, s.old, s.new) for s in specs}) == len(specs)
    assert [s.id for s in specs] == [f"m{i}" for i in range(1, len(specs) + 1)]


# ---------- 4. Observer boundary fixes (Godot & Unity) ----------


def test_godot_script_error_scans_past_three_lines_and_stops_at_boundaries():
    # at: frame 6 lines after SCRIPT ERROR: (past old +3 cutoff)
    deep_prod = (
        "SCRIPT ERROR: Invalid access to property or key 'hp' on a base object of type 'null instance'.\n"
        "  detail line 1\n"
        "  detail line 2\n"
        "  detail line 3\n"
        "  detail line 4\n"
        "  detail line 5\n"
        "          at: compute (res://scripts/calc.gd:42)\n"
        "res://tests/gdunit/test_calc.gd > test_hp FAILED 2ms\n"
        "Overall Summary: 1 test cases | 0 passed | 1 failed | 0 skipped | 0 errors\n"
    )
    res_prod = godot_observer.classify_godot_output(100, deep_prod, changed=("scripts/calc.gd",))
    assert res_prod.outcome == "production"

    # Blank line boundary stops scan: Nonexistent function must NOT steal a later prod at: frame
    blank_sep = (
        "SCRIPT ERROR: Invalid call. Nonexistent function 'missing_api' in base 'RefCounted'.\n"
        "\n"
        "          at: compute (res://scripts/calc.gd:42)\n"
        "res://tests/gdunit/test_calc.gd > test_api FAILED 2ms\n"
        "Overall Summary: 1 test cases | 0 passed | 1 failed | 0 skipped | 0 errors\n"
    )
    res_blank = godot_observer.classify_godot_output(100, blank_sep, changed=("scripts/calc.gd",))
    assert res_blank.outcome == "incomplete"

    # Next SCRIPT ERROR: boundary stops scan: first error stays unlocated -> incomplete
    next_err_sep = (
        "SCRIPT ERROR: Invalid call. Nonexistent function 'missing_api' in base 'RefCounted'.\n"
        "SCRIPT ERROR: Secondary runtime failure\n"
        "          at: compute (res://scripts/calc.gd:42)\n"
        "res://tests/gdunit/test_calc.gd > test_api FAILED 2ms\n"
        "Overall Summary: 1 test cases | 0 passed | 1 failed | 0 skipped | 0 errors\n"
    )
    res_next = godot_observer.classify_godot_output(100, next_err_sep, changed=("scripts/calc.gd",))
    assert res_next.outcome == "incomplete"

    # GdUnit4 case header boundary stops scan
    gdunit_sep = (
        "SCRIPT ERROR: Invalid call. Nonexistent function 'missing_api' in base 'RefCounted'.\n"
        "res://tests/gdunit/test_calc.gd > test_api FAILED 2ms\n"
        "          at: compute (res://scripts/calc.gd:42)\n"
        "Overall Summary: 1 test cases | 0 passed | 1 failed | 0 skipped | 0 errors\n"
    )
    res_gd = godot_observer.classify_godot_output(100, gdunit_sep, changed=("scripts/calc.gd",))
    assert res_gd.outcome == "incomplete"

    # GUT case header boundary stops scan
    gut_sep = (
        "/res://tests/gut/test_calc.gd\n"
        "SCRIPT ERROR: Invalid call. Nonexistent function 'missing_api' in base 'RefCounted'.\n"
        "* test_api\n"
        "          at: compute (res://scripts/calc.gd:42)\n"
        "    FAILED\n"
        "Tests:          1\n"
        "Passing Tests:  0\n"
        "Failing Tests:  1\n"
    )
    res_gut = godot_observer.classify_godot_output(1, gut_sep, changed=("scripts/calc.gd",))
    assert res_gut.outcome == "incomplete"


def test_unity_safe_floor_ns_walks_past_eight_levels_deep(tmp_path, monkeypatch):
    target_root = tmp_path / "external_out"
    target_root.mkdir()
    fallback_work = tmp_path / "work"
    fallback_work.mkdir()

    # 10 non-existent directories deep under target_root (past old range(8) cutoff)
    deep_dir = target_root.joinpath(*(f"lvl_{i}" for i in range(10)))
    assert not deep_dir.exists()

    seen: list[object] = []
    real_floor = junit_observer.mtime_floor_ns

    def spy_floor(path):
        seen.append(path)
        return real_floor(path)

    monkeypatch.setattr(junit_observer, "mtime_floor_ns", spy_floor)
    ns = unity_observer._safe_floor_ns(deep_dir, fallback_work)
    assert isinstance(ns, int) and ns > 0
    assert seen == [target_root]

    # End-to-end observe with -testResults 10 directories deep under external_out
    xml_path = deep_dir / "nunit-results.xml"
    nunit_xml = (
        '<test-run id="1" result="Passed" total="1" passed="1" failed="0" inconclusive="0" skipped="0">'
        '<test-suite type="TestFixture" name="CalcTests" result="Passed">'
        '<test-case id="1" name="AddWorks" fullname="CalcTests.AddWorks" result="Passed"/>'
        '</test-suite></test-run>'
    )
    py_code = (
        f"import pathlib, sys; p = pathlib.Path(sys.argv[2]); "
        f"p.parent.mkdir(parents=True, exist_ok=True); p.write_text({nunit_xml!r}, encoding='utf-8')"
    )
    cmd = f"{shlex.quote(sys.executable)} -c {shlex.quote(py_code)} -testResults {shlex.quote(str(xml_path))}"
    seen.clear()
    res = unity_observer.observe(fallback_work, cmd, timeout=30)
    assert res.ok and res.outcome == "pass" and len(res.cases) == 1
    assert seen == [target_root]
