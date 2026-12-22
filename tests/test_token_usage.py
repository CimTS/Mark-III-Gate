"""Token-usage and latency history: LLM parsing, report line, JSONL ledger and the stats subcommand.

New symbols are looked up with getattr so that on a base revision every test fails with an
AssertionError on the missing behaviour rather than an import error.
"""
from __future__ import annotations

import importlib
import json
import os
import stat

import pytest

from mark_skeptic import cli, llm, report
from mark_skeptic.models import Evidence, GateResult, IdentityResult, LlmStatus, Report


def _tu():
    try:
        return importlib.import_module("mark_skeptic.token_usage")
    except ImportError:
        pytest.fail("mark_skeptic.token_usage is missing")


def _capture():
    tu = _tu()
    assert hasattr(tu, "capture"), "token_usage.capture missing"
    return tu


class _Resp:
    def __init__(self, payload: bytes):
        self._payload = payload

    def read(self, *args):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _opener(frame: dict, calls: list | None = None):
    def opener(req, timeout):
        if calls is not None:
            calls.append(req.full_url)
        return _Resp(json.dumps(frame).encode())
    return opener


def _ollama(content='{"mutants": []}', **extra):
    return {"message": {"role": "assistant", "content": content}, "done": True, **extra}


def _openai(content='{"mutants": []}', **extra):
    return {"choices": [{"message": {"role": "assistant", "content": content}}], **extra}


# ---------- parsing ----------

def test_ollama_usage_fields_are_parsed():
    tu = _tu()
    call = tu.parse_usage(_ollama(prompt_eval_count=120, eval_count=30, total_duration=2_500_000_000),
                          "ollama", wall_ms=2600)
    assert (call.prompt_tokens, call.completion_tokens, call.total_tokens) == (120, 30, 150)
    assert call.elapsed_ms == 2600


def test_openai_usage_fields_are_parsed():
    tu = _tu()
    call = tu.parse_usage(_openai(usage={"prompt_tokens": 200, "completion_tokens": 45, "total_tokens": 245}),
                          "openai", wall_ms=900)
    assert (call.prompt_tokens, call.completion_tokens, call.total_tokens, call.elapsed_ms) == (200, 45, 245, 900)


def test_openai_missing_total_is_sum_only_when_both_parts_known():
    tu = _tu()
    both = tu.parse_usage(_openai(usage={"prompt_tokens": 10, "completion_tokens": 5}), "openai", wall_ms=1)
    assert both.total_tokens == 15
    part = tu.parse_usage(_openai(usage={"prompt_tokens": 10}), "openai", wall_ms=1)
    assert (part.prompt_tokens, part.completion_tokens, part.total_tokens) == (10, None, None)


@pytest.mark.parametrize("frame,api", [
    (_ollama(), "ollama"),
    (_openai(), "openai"),
    (_openai(usage="nonsense"), "openai"),
    (_openai(usage={"prompt_tokens": "12", "completion_tokens": True, "total_tokens": -1}), "openai"),
    (_ollama(prompt_eval_count=-5, eval_count=1.5), "ollama"),
])
def test_missing_or_invalid_usage_is_unavailable_not_guessed(frame, api):
    tu = _tu()
    call = tu.parse_usage(frame, api, wall_ms=7)
    assert (call.prompt_tokens, call.completion_tokens, call.total_tokens) == (None, None, None)
    assert call.elapsed_ms == 7


def test_ollama_total_is_unavailable_when_one_part_missing():
    tu = _tu()
    call = tu.parse_usage(_ollama(prompt_eval_count=50), "ollama", wall_ms=3)
    assert (call.prompt_tokens, call.completion_tokens, call.total_tokens) == (50, None, None)


# ---------- capture through chat ----------

def test_chat_records_every_call_in_active_capture(monkeypatch):
    tu = _capture()
    monkeypatch.delenv(llm.API_KEY_ENV, raising=False)
    with tu.capture() as calls:
        out = llm.chat("p", {}, "http://127.0.0.1:1", "m", opener=_opener(_ollama(prompt_eval_count=9, eval_count=1)))
        llm.chat("p", {}, "http://127.0.0.1:1/v1", "m",
                 opener=_opener(_openai(usage={"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6})))
    assert out == {"mutants": []}
    assert len(calls) == 2
    assert (calls[0].api, calls[0].prompt_tokens, calls[0].completion_tokens) == ("ollama", 9, 1)
    assert (calls[1].api, calls[1].prompt_tokens, calls[1].total_tokens) == ("openai", 4, 6)
    assert all(isinstance(c.elapsed_ms, int) and c.elapsed_ms >= 0 for c in calls)


def test_chat_outside_capture_is_unchanged_and_records_nothing(monkeypatch):
    tu = _capture()
    monkeypatch.delenv(llm.API_KEY_ENV, raising=False)
    assert llm.chat("p", {}, "http://127.0.0.1:1", "m", opener=_opener(_ollama())) == {"mutants": []}
    with tu.capture() as calls:
        pass
    assert calls == []


def test_failed_transport_counts_as_call_with_unavailable_tokens(monkeypatch):
    import urllib.error
    tu = _capture()
    monkeypatch.delenv(llm.API_KEY_ENV, raising=False)

    def failing(req, timeout):
        raise urllib.error.URLError(ConnectionRefusedError())

    with tu.capture() as calls, pytest.raises(llm.LlmError):
        llm.chat("p", {}, "http://127.0.0.1:1", "m", opener=failing, retries=1, retry_backoff=0)
    assert len(calls) == 2  # the attempt and its one retry
    assert all(c.prompt_tokens is None and c.total_tokens is None for c in calls)


def test_invalid_reply_still_records_reported_usage(monkeypatch):
    tu = _capture()
    monkeypatch.delenv(llm.API_KEY_ENV, raising=False)
    with tu.capture() as calls, pytest.raises(llm.LlmError):
        llm.chat("p", {}, "http://127.0.0.1:1", "m",
                 opener=_opener(_ollama(content="not json", prompt_eval_count=11, eval_count=2)))
    assert len(calls) == 1
    assert (calls[0].prompt_tokens, calls[0].completion_tokens, calls[0].total_tokens) == (11, 2, 13)


def test_aggregate_totals_and_unavailable_propagation():
    tu = _tu()
    C = tu.CallUsage
    none = tu.aggregate([], api="ollama", model="m")
    assert (none.calls, none.prompt_tokens, none.completion_tokens, none.total_tokens, none.elapsed_ms) == (0, 0, 0, 0, 0)
    agg = tu.aggregate([C("ollama", 10, 5, 15, 100), C("ollama", 20, 7, 27, 50)], api="ollama", model="m")
    assert (agg.calls, agg.prompt_tokens, agg.completion_tokens, agg.total_tokens, agg.elapsed_ms) == (2, 30, 12, 42, 150)
    partial = tu.aggregate([C("ollama", 10, 5, 15, 100), C("ollama", None, 7, None, 50)], api="ollama", model="m")
    assert (partial.calls, partial.prompt_tokens, partial.completion_tokens, partial.total_tokens) == (2, None, 12, None)
    assert partial.elapsed_ms == 150


# ---------- report ----------

_FAKE_LLM = LlmStatus(True, "ollama", "fake")


def _report(usage=None, llm_status=_FAKE_LLM):
    ev = Evidence(
        identity=IdentityResult(True, "a" * 40, "b" * 40, "c" * 40, ("calc.py",)),
        scope=__import__("mark_skeptic.models", fromlist=["ScopeResult"]).ScopeResult(True),
        gate=GateResult(True, True, 0, 2, "gate passed (2 passed)"),
        llm=llm_status,
    )
    if usage is not None:
        assert hasattr(ev, "usage"), "Evidence.usage missing"
        import dataclasses
        ev = dataclasses.replace(ev, usage=usage)
    return report.render(Report("REAL", (), ev))


def test_report_has_compact_token_usage_line():
    tu = _tu()
    usage = tu.RunUsage(calls=2, prompt_tokens=30, completion_tokens=12, total_tokens=42, elapsed_ms=150,
                        api="ollama", model="fake")
    text = _report(usage)
    line = [ln for ln in text.splitlines() if ln.startswith("Token usage:")]
    expected = ("Token usage: calls=2 prompt_tokens=30 completion_tokens=12 total_tokens=42 "
                "elapsed_ms=150 model=fake api=ollama")
    assert line == [expected]
    assert text.index("Token usage:") > text.index("LLM: ")


def test_report_marks_unavailable_tokens():
    tu = _tu()
    usage = tu.RunUsage(calls=1, prompt_tokens=None, completion_tokens=3, total_tokens=None, elapsed_ms=9,
                        api="openai", model="fake")
    text = _report(usage)
    assert ("Token usage: calls=1 prompt_tokens=unavailable completion_tokens=3 total_tokens=unavailable "
            "elapsed_ms=9 model=fake api=openai") in text.splitlines()


def test_report_without_usage_shows_zero_calls():
    _tu()
    text = _report(llm_status=LlmStatus(False))
    assert "Token usage: calls=0 " in text


# ---------- CLI ledger ----------

def _records(path):
    return [json.loads(ln) for ln in path.read_text().splitlines() if ln.strip()]


FIELDS = ["ts_utc", "repo", "head_sha", "base_ref", "model", "api", "verdict", "mutants_proposed",
          "mutants_killed", "calls", "prompt_tokens", "completion_tokens", "total_tokens", "elapsed_ms"]


def test_cli_appends_one_record_per_run_with_usage(bugfix_repo, run_cli, fake_llm, tmp_path, monkeypatch):
    _tu()
    monkeypatch.delenv("MARK_SKEPTIC_TOKEN_LOG", raising=False)
    repo, base, head = bugfix_repo
    fake_llm.mutants = [{"path": "calc.py", "old": "return a + b", "new": "return a - b"}]
    log = tmp_path / "tokens.jsonl"
    rc, out, text = run_cli(repo, base, "--head", head, "--llm-url", fake_llm.url, "--llm-model", "fake",
                            "--token-log", str(log))
    assert rc == 0, out
    recs = _records(log)
    assert len(recs) == 1
    rec = recs[0]
    assert list(rec) == FIELDS
    assert rec["verdict"] == "REAL"
    assert rec["head_sha"] == head and rec["base_ref"] == base
    assert rec["model"] == "fake" and rec["api"] == "ollama"
    assert rec["calls"] == 1
    assert rec["mutants_proposed"] == 1 and rec["mutants_killed"] == 1
    assert rec["prompt_tokens"] is None and rec["total_tokens"] is None  # fake server reports no usage
    assert rec["ts_utc"].endswith("Z")
    assert "Token usage: calls=1 " in text
    run_cli(repo, base, "--head", head, "--llm-url", fake_llm.url, "--llm-model", "fake",
            "--token-log", str(log))
    assert len(_records(log)) == 2
    assert stat.S_IMODE(log.stat().st_mode) & 0o022 == 0


def test_env_var_enables_log_and_cli_flag_takes_precedence(bugfix_repo, run_cli, tmp_path, monkeypatch):
    _tu()
    repo, base, head = bugfix_repo
    env_log = tmp_path / "env.jsonl"
    cli_log = tmp_path / "cli.jsonl"
    monkeypatch.setenv("MARK_SKEPTIC_TOKEN_LOG", str(env_log))
    run_cli(repo, base, "--head", head, "--no-llm", "--allow-deterministic-only")
    assert env_log.exists() and len(_records(env_log)) == 1
    assert _records(env_log)[0]["calls"] == 0
    run_cli(repo, base, "--head", head, "--no-llm", "--allow-deterministic-only",
            "--token-log", str(cli_log))
    assert cli_log.exists() and len(_records(cli_log)) == 1
    assert len(_records(env_log)) == 1


def test_no_log_written_when_unset(bugfix_repo, run_cli, tmp_path, monkeypatch):
    monkeypatch.delenv("MARK_SKEPTIC_TOKEN_LOG", raising=False)
    repo, base, head = bugfix_repo
    run_cli(repo, base, "--head", head, "--no-llm", "--allow-deterministic-only")
    assert not list(tmp_path.glob("*.jsonl"))


def test_failing_verdict_is_logged_too(make_repo, run_cli, tmp_path, monkeypatch):
    from conftest import BASE_CALC
    _tu()
    monkeypatch.delenv("MARK_SKEPTIC_TOKEN_LOG", raising=False)
    repo, base, head = make_repo({"calc.py": BASE_CALC, "tests/__init__.py": "",
                                  "tests/test_calc.py": "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n"},
                                 {"calc.py": BASE_CALC + "\n\ndef sub(a, b):\n    return a - b\n"})
    log = tmp_path / "t.jsonl"
    rc, _out, _text = run_cli(repo, base, "--head", head, "--no-llm", "--allow-deterministic-only",
                              "--token-log", str(log))
    assert rc != 0
    recs = _records(log)
    assert len(recs) == 1 and recs[0]["verdict"] != "REAL"


def test_error_verdict_is_logged(tmp_path, monkeypatch, capsys):
    _tu()
    monkeypatch.delenv("MARK_SKEPTIC_TOKEN_LOG", raising=False)
    log = tmp_path / "t.jsonl"
    rc = cli.main(["--repo", str(tmp_path / "missing"), "--base", "main", "--no-competing-check",
                   "--tmp-root", str(tmp_path / "s"), "--out", str(tmp_path / "v.md"), "--max-tmp-used", "1.0",
                   "--token-log", str(log)])
    assert rc == 3
    recs = _records(log)
    assert len(recs) == 1 and recs[0]["verdict"] == "ERROR"


def test_symlink_target_is_rejected_without_touching_victim(bugfix_repo, run_cli, tmp_path, monkeypatch, capsys):
    _tu()
    monkeypatch.delenv("MARK_SKEPTIC_TOKEN_LOG", raising=False)
    repo, base, head = bugfix_repo
    victim = tmp_path / "victim.txt"
    victim.write_text("keep\n")
    link = tmp_path / "link.jsonl"
    link.symlink_to(victim)
    rc, out, _text = run_cli(repo, base, "--head", head, "--no-llm", "--allow-deterministic-only",
                             "--token-log", str(link))
    assert victim.read_text() == "keep\n"
    assert link.is_symlink()
    assert "VERDICT: REAL" in out
    assert rc == 0


@pytest.mark.parametrize("kind", ["directory", "fifo"])
def test_non_regular_target_is_rejected(bugfix_repo, run_cli, tmp_path, monkeypatch, kind):
    _tu()
    monkeypatch.delenv("MARK_SKEPTIC_TOKEN_LOG", raising=False)
    repo, base, head = bugfix_repo
    target = tmp_path / "odd"
    if kind == "directory":
        target.mkdir()
    else:
        os.mkfifo(target)
    rc, out, _text = run_cli(repo, base, "--head", head, "--no-llm", "--allow-deterministic-only",
                            "--token-log", str(target))
    assert rc == 0 and "VERDICT: REAL" in out
    if kind == "directory":
        assert list(target.iterdir()) == []


def test_unwritable_target_does_not_mask_verdict(bugfix_repo, run_cli, tmp_path, monkeypatch):
    _tu()
    monkeypatch.delenv("MARK_SKEPTIC_TOKEN_LOG", raising=False)
    if os.geteuid() == 0:
        pytest.skip("root ignores directory write permissions")
    repo, base, head = bugfix_repo
    ro = tmp_path / "ro"
    ro.mkdir()
    ro.chmod(0o555)
    try:
        rc, out, _text = run_cli(repo, base, "--head", head, "--no-llm", "--allow-deterministic-only",
                                 "--token-log", str(ro / "t.jsonl"))
    finally:
        ro.chmod(0o755)
    assert rc == 0 and "VERDICT: REAL" in out
    assert not (ro / "t.jsonl").exists()


def test_log_never_contains_api_key_or_prompt(bugfix_repo, run_cli, fake_llm, tmp_path, monkeypatch):
    _tu()
    monkeypatch.delenv("MARK_SKEPTIC_TOKEN_LOG", raising=False)
    monkeypatch.setenv(llm.API_KEY_ENV, "sk-super-secret-value")
    repo, base, head = bugfix_repo
    fake_llm.mutants = [{"path": "calc.py", "old": "return a + b", "new": "return a - b"}]
    log = tmp_path / "t.jsonl"
    run_cli(repo, base, "--head", head, "--llm-url", fake_llm.url + "/v1", "--llm-model", "fake",
            "--token-log", str(log))
    body = log.read_text()
    assert "sk-super-secret-value" not in body
    assert "mutation tester" not in body
    assert fake_llm.url not in body
    assert set(_records(log)[0]) == set(FIELDS)


# ---------- stats ----------

def _write_log(path, rows):
    path.write_text("".join((r if isinstance(r, str) else json.dumps(r)) + "\n" for r in rows))


def _row(model="m1", api="ollama", verdict="REAL", prompt=100, completion=10, total=110, elapsed=1000):
    return {"ts_utc": "2026-01-01T00:00:00Z", "repo": ".", "head_sha": "a" * 40, "base_ref": "main",
            "model": model, "api": api, "verdict": verdict, "mutants_proposed": 1, "mutants_killed": 1,
            "calls": 1, "prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": total,
            "elapsed_ms": elapsed}


def test_stats_groups_by_model_and_api(tmp_path, capsys, monkeypatch):
    _tu()
    monkeypatch.delenv("MARK_SKEPTIC_TOKEN_LOG", raising=False)
    log = tmp_path / "t.jsonl"
    _write_log(log, [_row(prompt=100, elapsed=1000), _row(verdict="WEAK", prompt=300, elapsed=3000),
                     _row(prompt=200, elapsed=500), _row(model="m1", api="openai", prompt=50),
                     "{not json", "[1, 2]", ""])
    before = log.read_bytes()
    rc = cli.main(["stats", "--token-log", str(log), "--json"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["malformed_lines"] == 2
    groups = {(g["model"], g["api"]): g for g in data["groups"]}
    g = groups[("m1", "ollama")]
    assert (g["runs"], g["passed"], g["failed"]) == (3, 2, 1)
    assert g["prompt_tokens"] == {"total": 600, "avg": 200.0, "median": 200.0, "known": 3}
    assert g["elapsed_ms"]["total"] == 4500
    assert g["completion_tokens"]["total"] == 30 and g["total_tokens"]["total"] == 330
    assert groups[("m1", "openai")]["runs"] == 1
    assert log.read_bytes() == before  # read-only


def test_stats_unavailable_tokens_are_excluded_from_token_stats(tmp_path, capsys, monkeypatch):
    _tu()
    monkeypatch.delenv("MARK_SKEPTIC_TOKEN_LOG", raising=False)
    log = tmp_path / "t.jsonl"
    _write_log(log, [_row(prompt=100), _row(prompt=None, completion=None, total=None), _row(prompt=300)])
    assert cli.main(["stats", "--token-log", str(log), "--json"]) == 0
    g = json.loads(capsys.readouterr().out)["groups"][0]
    assert g["runs"] == 3
    assert g["prompt_tokens"] == {"total": 400, "avg": 200.0, "median": 200.0, "known": 2}


def test_stats_all_unavailable_reports_null(tmp_path, capsys, monkeypatch):
    _tu()
    log = tmp_path / "t.jsonl"
    _write_log(log, [_row(prompt=None)])
    assert cli.main(["stats", "--token-log", str(log), "--json"]) == 0
    g = json.loads(capsys.readouterr().out)["groups"][0]
    assert g["prompt_tokens"] == {"total": None, "avg": None, "median": None, "known": 0}


def test_stats_last_n_uses_most_recent_records(tmp_path, capsys, monkeypatch):
    _tu()
    log = tmp_path / "t.jsonl"
    _write_log(log, [_row(prompt=1), _row(prompt=2), _row(prompt=4), _row(prompt=8)])
    assert cli.main(["stats", "--token-log", str(log), "--json", "--last", "2"]) == 0
    g = json.loads(capsys.readouterr().out)["groups"][0]
    assert g["runs"] == 2 and g["prompt_tokens"]["total"] == 12


@pytest.mark.parametrize("bad", ["0", "-1", "x"])
def test_stats_rejects_bad_last(tmp_path, bad):
    _tu()
    log = tmp_path / "t.jsonl"
    _write_log(log, [_row()])
    assert cli.main(["stats", "--token-log", str(log), "--last", bad]) == 3


def test_stats_text_output_and_env_log(tmp_path, capsys, monkeypatch):
    _tu()
    log = tmp_path / "t.jsonl"
    _write_log(log, [_row(), _row(verdict="SUSPICIOUS")])
    monkeypatch.setenv("MARK_SKEPTIC_TOKEN_LOG", str(log))
    assert cli.main(["stats"]) == 0
    out = capsys.readouterr().out
    assert "m1" in out and "ollama" in out and "runs=2" in out and "passed=1" in out and "failed=1" in out
    assert "malformed_lines=0" in out


def test_stats_without_log_path_is_usage_error(monkeypatch, capsys):
    _tu()
    monkeypatch.delenv("MARK_SKEPTIC_TOKEN_LOG", raising=False)
    assert cli.main(["stats"]) == 3


def test_stats_missing_file_is_error(tmp_path):
    _tu()
    assert cli.main(["stats", "--token-log", str(tmp_path / "nope.jsonl")]) == 3


def test_stats_refuses_symlink(tmp_path):
    _tu()
    log = tmp_path / "t.jsonl"
    _write_log(log, [_row()])
    link = tmp_path / "l.jsonl"
    link.symlink_to(log)
    assert cli.main(["stats", "--token-log", str(link)]) == 3


def test_plain_invocation_still_requires_base_and_parses_as_before(bugfix_repo, run_cli, capsys):
    repo, base, head = bugfix_repo
    _rc, out, _text = run_cli(repo, base, "--head", head, "--no-llm", "--allow-deterministic-only")
    assert "VERDICT: " in out
    with pytest.raises(SystemExit) as exc:
        cli.main(["--repo", str(repo)])
    assert exc.value.code == 3
    with pytest.raises(SystemExit):
        cli.main(["--version"])
