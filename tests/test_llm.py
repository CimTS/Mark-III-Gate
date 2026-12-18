"""LLM client paths against a local fake server; errors stay bounded codes."""
from __future__ import annotations

import json
import socket

import pytest

from mark_skeptic import llm


def test_ollama_path(fake_llm):
    fake_llm.mutants = [{"path": "a.py", "old": "x", "new": "y"}]
    specs = llm.propose_mutants("DIFF", fake_llm.url, "m1")
    assert [(s.id, s.path, s.old, s.new) for s in specs] == [("m1", "a.py", "x", "y")]
    path, body = fake_llm.requests[0]
    assert path == "/api/chat"
    assert body["stream"] is False and body["options"]["temperature"] == 0
    assert body["format"] == llm.MUTANT_SCHEMA
    assert body["messages"][0]["content"].endswith("DIFF")


def test_openai_compatible_path_with_bearer(fake_llm, monkeypatch):
    monkeypatch.setenv(llm.API_KEY_ENV, "test-key")
    fake_llm.mutants = [{"path": "a.py", "old": "x", "new": "y"}]
    seen = {}
    import urllib.request

    def opener(req, timeout):
        seen["auth"] = req.get_header("Authorization")
        return urllib.request.urlopen(req, timeout=timeout)
    specs = llm.propose_mutants("DIFF", fake_llm.url + "/v1", "m2", opener=opener)
    assert len(specs) == 1
    path, body = fake_llm.requests[0]
    assert path == "/v1/chat/completions"
    assert body["temperature"] == 0 and body["response_format"] == {"type": "json_object"}
    assert seen["auth"] == "Bearer test-key"


def test_forced_api_choice(fake_llm):
    fake_llm.mutants = []
    llm.propose_mutants("D", fake_llm.url, "m", api="openai")
    assert fake_llm.requests[-1][0] == "/v1/chat/completions"


def test_fenced_json_content_is_accepted(fake_llm):
    fake_llm.raw_content = "```json\n" + json.dumps({"mutants": [{"path": "a.py", "old": "1", "new": "2"}]}) + "\n```"
    assert len(llm.propose_mutants("D", fake_llm.url, "m")) == 1


def test_malformed_items_are_dropped_but_shape_errors_raise(fake_llm):
    fake_llm.mutants = [{"path": "a.py", "old": "1"}, "junk", {"path": "a.py", "old": "1", "new": "2"}]
    assert [s.id for s in llm.propose_mutants("D", fake_llm.url, "m")] == ["m1"]
    fake_llm.raw_content = json.dumps({"mutants": "nope"})
    with pytest.raises(llm.LlmError) as exc:
        llm.propose_mutants("D", fake_llm.url, "m")
    assert exc.value.code == "llm_invalid"


@pytest.mark.parametrize("content", ["not json", "[1, 2]", '{"mutants": [], "mutants": []}'])
def test_invalid_content_is_bounded_error(fake_llm, content):
    fake_llm.raw_content = content
    with pytest.raises(llm.LlmError) as exc:
        llm.propose_mutants("D", fake_llm.url, "m")
    assert exc.value.code == "llm_invalid"


def test_transport_failure_is_bounded_error():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    with pytest.raises(llm.LlmError) as exc:
        llm.propose_mutants("D", f"http://127.0.0.1:{port}", "m", timeout=5)
    assert exc.value.code == "llm_transport"


def test_not_found_endpoint_is_transport_error(fake_llm):
    with pytest.raises(llm.LlmError) as exc:
        llm.chat("p", {}, fake_llm.url + "/elsewhere/chat/completions", "m", api="openai")
    assert exc.value.code == "llm_transport"


@pytest.mark.parametrize("url,api,expected", [
    ("http://h:11434", "auto", "http://h:11434/api/chat"),
    ("http://h:11434/", "ollama", "http://h:11434/api/chat"),
    ("http://h:11434/api/chat", "auto", "http://h:11434/api/chat"),
    ("http://h:8080/v1", "auto", "http://h:8080/v1/chat/completions"),
    ("http://h:8080/v1/chat/completions", "auto", "http://h:8080/v1/chat/completions"),
    ("https://h/openai/v1/", "auto", "https://h/openai/v1/chat/completions"),
    ("http://h:8080", "openai", "http://h:8080/v1/chat/completions"),
])
def test_endpoint_resolution(url, api, expected):
    assert llm.endpoint(url, llm.detect_api(url, api)) == expected


@pytest.mark.parametrize("url", ["ftp://h/x", "localhost:11434", "file:///etc/passwd"])
def test_bad_url_is_config_error(url):
    with pytest.raises(llm.LlmError) as exc:
        llm.chat("p", {}, url, "m")
    assert exc.value.code == "llm_config"


def test_missing_model_is_config_error():
    with pytest.raises(llm.LlmError) as exc:
        llm.chat("p", {}, "http://127.0.0.1:1", "")
    assert exc.value.code == "llm_config"


def test_transport_diagnostics_are_sanitized_and_no_secret_or_url_leaks():
    import io
    import urllib.error

    secret_url = "https://user:super-secret@internal.example.test/api/chat?token=sk-leak"
    calls = []

    def opener_404(req, timeout):
        calls.append(req.full_url)
        raise urllib.error.HTTPError(
            secret_url,
            404,
            "Not Found: model secret-model missing",
            {"Authorization": "Bearer sk-leak"},
            io.BytesIO(b"secret body with internal path /private/keys"),
        )

    with pytest.raises(llm.LlmError) as exc:
        llm.chat("p", {}, "http://127.0.0.1:11434", "m", opener=opener_404, retry_backoff=0)
    assert exc.value.code == "llm_transport"
    assert exc.value.detail == "HTTP 404 Not Found"
    assert len(calls) == 1  # permanent 404 is not retried
    combined = f"{exc.value} {exc.value.detail}"
    for leak in ("super-secret", "sk-leak", "internal.example.test", "/private/keys"):
        assert leak not in combined

    def opener_timeout(req, timeout):
        raise urllib.error.URLError(TimeoutError("timed out talking to secret-host.local"))

    with pytest.raises(llm.LlmError) as exc2:
        llm.chat("p", {}, "http://127.0.0.1:11434", "m", opener=opener_timeout, retries=0)
    assert exc2.value.code == "llm_transport"
    assert exc2.value.detail == "TimeoutError"
    assert "secret-host.local" not in f"{exc2.value} {exc2.value.detail}"


def test_transient_transport_error_retries_once_and_succeeds():
    import io
    import urllib.error

    class _Resp:
        def __init__(self, payload: bytes):
            self._payload = payload

        def read(self) -> bytes:
            return self._payload

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    body = json.dumps({"message": {"content": json.dumps({"mutants": [{"path": "a.py", "old": "1", "new": "2"}]})}}).encode()
    calls = []
    sleeps = []

    def opener_timeout_then_ok(req, timeout):
        calls.append(1)
        if len(calls) == 1:
            raise TimeoutError("timed out")
        return _Resp(body)

    specs = llm.propose_mutants(
        "DIFF", "http://127.0.0.1:11434", "m",
        opener=opener_timeout_then_ok, retry_backoff=0.25, _sleep=sleeps.append,
    )
    assert len(specs) == 1
    assert len(calls) == 2
    assert sleeps == [0.25]

    calls.clear()
    sleeps.clear()

    def opener_503_then_ok(req, timeout):
        calls.append(1)
        if len(calls) == 1:
            raise urllib.error.HTTPError("http://127.0.0.1:11434/api/chat", 503, "Service Unavailable", {}, io.BytesIO(b""))
        return _Resp(body)

    specs2 = llm.propose_mutants(
        "DIFF", "http://127.0.0.1:11434", "m",
        opener=opener_503_then_ok, retry_backoff=0.1, _sleep=sleeps.append,
    )
    assert len(specs2) == 1
    assert len(calls) == 2
    assert sleeps == [0.1]


def test_transient_transport_error_fails_closed_after_retry_exhausted():
    calls = []
    sleeps = []

    def opener_always_reset(req, timeout):
        calls.append(1)
        raise ConnectionResetError("connection reset by peer")

    with pytest.raises(llm.LlmError) as exc:
        llm.chat(
            "p", {}, "http://127.0.0.1:11434", "m",
            opener=opener_always_reset, retry_backoff=0.1, _sleep=sleeps.append,
        )
    assert exc.value.code == "llm_transport"
    assert exc.value.detail == "ConnectionResetError"
    assert len(calls) == 2
    assert sleeps == [0.1]


def test_verdict_surfaces_sanitized_llm_transport_detail():
    from mark_skeptic import verdict
    from mark_skeptic.models import Evidence, IdentityResult, LlmStatus, ScopeResult

    ev = Evidence(
        identity=IdentityResult(True, "a" * 40, "b" * 40, "c" * 40, ("a.py",)),
        scope=ScopeResult(True),
        llm=LlmStatus(True, "ollama", "m", "llm_transport", detail="HTTP 404 Not Found"),
    )
    label, reasons, _ = verdict.decide(ev)
    assert label == "SUSPICIOUS"
    assert reasons == ("LLM mutation review unavailable (llm_transport: HTTP 404 Not Found)",)
