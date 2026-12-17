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
