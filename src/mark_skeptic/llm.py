"""Mutant proposals from a local or remote LLM: Ollama /api/chat or OpenAI-compatible /v1/chat/completions.

The model only proposes candidates. Every candidate is validated and executed by mutants.py,
and only test results decide anything. Errors cross this boundary as bounded codes, never text.
"""
from __future__ import annotations

import http
import http.client
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from mark_skeptic.models import MutantSpec

LLM_TIMEOUT = 300
LLM_TRANSPORT_RETRIES = 1
LLM_RETRY_BACKOFF = 1.0
_TRANSIENT_HTTP_CODES = frozenset({408, 429, 500, 502, 503, 504})
MAX_DIFF_CHARS = 60000
MAX_MUTANTS = 12
API_KEY_ENV = "MARK_SKEPTIC_LLM_API_KEY"
APIS = ("auto", "ollama", "openai")

MUTANT_SCHEMA = {"type": "object", "required": ["mutants"], "properties": {"mutants": {
    "type": "array", "maxItems": MAX_MUTANTS, "items": {"type": "object", "required": ["path", "old", "new"],
    "properties": {"path": {"type": "string"}, "old": {"type": "string"}, "new": {"type": "string"}}}}}}

MUTANT_PROMPT = (
    "You are a mutation tester. From this diff propose at most 12 single-edit behavioural mutants of the "
    "PRODUCTION code it adds or changes (never test files). Each mutant gives a repository-relative file path, "
    "an exact 'old' snippet that occurs exactly once in that file after the patch and lies on a line the "
    "patch added or changed, and a behaviour-changing 'new' snippet. Keep the file syntactically valid.\n"
    "The production code may be in any language (for example Python, JavaScript, TypeScript, CSS, Go or Rust); "
    "never propose mutants of test files or lockfiles.\n"
    "NEVER propose semantically equivalent mutants or refactors that preserve all observable outputs.\n"
    "Answer with JSON only, matching this schema: " + json.dumps(MUTANT_SCHEMA) + "\n\nDIFF:\n")


class LlmError(RuntimeError):
    """Only the bounded code and sanitized transport detail may reach the report."""

    CODES = ("llm_transport", "llm_invalid", "llm_config")

    def __init__(self, message: str, code: str = "llm_invalid", detail: str = ""):
        super().__init__(message)
        self.code = code if code in self.CODES else "llm_invalid"
        self.detail = detail


def _sanitize_transport_error(exc: Exception) -> str:
    """Return a bounded, secret-free transport diagnostic (never raw URLs, headers, or bodies)."""
    if isinstance(exc, urllib.error.HTTPError):
        try:
            phrase = http.HTTPStatus(exc.code).phrase
            return f"HTTP {exc.code} {phrase}"
        except ValueError:
            return f"HTTP {exc.code}"
    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        if isinstance(reason, BaseException):
            return type(reason).__name__
        return "URLError"
    return type(exc).__name__


def _is_transient_transport_error(exc: Exception) -> bool:
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in _TRANSIENT_HTTP_CODES
    return isinstance(exc, (urllib.error.URLError, http.client.HTTPException, OSError))


class DuplicateField(ValueError):
    pass


def _unique(pairs) -> dict:
    obj = dict(pairs)
    if len(pairs) != len(obj):
        raise DuplicateField("duplicate JSON field")
    return obj


def detect_api(url: str, api: str = "auto") -> str:
    if api not in APIS:
        raise LlmError(f"unknown api {api!r}", "llm_config")
    if api != "auto":
        return api
    path = urllib.parse.urlsplit(url).path.rstrip("/")
    return "openai" if path.endswith(("/v1", "/chat/completions")) or "/v1/" in path + "/" else "ollama"


def endpoint(url: str, api: str) -> str:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise LlmError("LLM url must be http(s)://host[:port][/path]", "llm_config")
    u = url.rstrip("/")
    if api == "ollama":
        return u if u.endswith("/api/chat") else u + "/api/chat"
    if u.endswith("/chat/completions"):
        return u
    return u + "/chat/completions" if u.endswith("/v1") else u + "/v1/chat/completions"


def _content_json(content: str) -> dict:
    text = content.strip()
    fence = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text, re.DOTALL)
    if fence:
        text = fence.group(1)
    data = json.loads(text, object_pairs_hook=_unique)
    if not isinstance(data, dict):
        raise TypeError("model content is not a JSON object")
    return data


def chat(prompt: str, schema: dict, url: str, model: str, *, api: str = "auto",
         timeout: float = LLM_TIMEOUT, api_key: str | None = None, opener=None,
         retries: int = LLM_TRANSPORT_RETRIES, retry_backoff: float = LLM_RETRY_BACKOFF,
         _sleep=time.sleep) -> dict:
    """One deterministic (temperature 0, seed 0) JSON completion."""
    if not model:
        raise LlmError("an LLM model name is required", "llm_config")
    kind = detect_api(url, api)
    target = endpoint(url, kind)
    messages = [{"role": "user", "content": prompt}]
    if kind == "ollama":
        payload = {"model": model, "stream": False, "format": schema, "options": {"temperature": 0, "seed": 0},
                   "messages": messages}
    else:
        payload = {"model": model, "stream": False, "temperature": 0, "seed": 0, "messages": messages,
                   "response_format": {"type": "json_object"}}
    headers = {"Content-Type": "application/json"}
    key = api_key if api_key is not None else os.environ.get(API_KEY_ENV, "")
    if key:
        headers["Authorization"] = f"Bearer {key}"
    max_retries = max(0, retries)
    open_fn = opener or urllib.request.urlopen
    for attempt in range(max_retries + 1):
        req = urllib.request.Request(target, data=json.dumps(payload).encode(), headers=headers, method="POST")
        try:
            with open_fn(req, timeout=timeout) as resp:
                frame = json.loads(resp.read(), object_pairs_hook=_unique)
            if kind == "ollama":
                content = frame["message"]["content"]
            else:
                content = frame["choices"][0]["message"]["content"]
            if not isinstance(content, str):
                raise TypeError("content is not a string")
            return _content_json(content)
        except (urllib.error.URLError, http.client.HTTPException, OSError) as exc:
            if attempt < max_retries and _is_transient_transport_error(exc):
                if retry_backoff > 0:
                    _sleep(retry_backoff)
                continue
            detail = _sanitize_transport_error(exc)
            raise LlmError(f"LLM transport failed ({detail})", "llm_transport", detail=detail) from exc
        except (ValueError, KeyError, TypeError, IndexError, AttributeError, RecursionError) as exc:
            raise LlmError("invalid LLM response", "llm_invalid") from exc
    raise LlmError("LLM transport failed", "llm_transport")


def propose_mutants(diff: str, url: str, model: str, **kwargs) -> tuple[MutantSpec, ...]:
    data = chat(MUTANT_PROMPT + diff[:MAX_DIFF_CHARS], MUTANT_SCHEMA, url, model, **kwargs)
    items = data.get("mutants")
    if not isinstance(items, list):
        raise LlmError("mutant reply outside schema", "llm_invalid")
    specs = []
    for m in items[:MAX_MUTANTS]:
        if isinstance(m, dict) and all(isinstance(m.get(k), str) for k in ("path", "old", "new")):
            specs.append(MutantSpec(f"m{len(specs) + 1}", m["path"], m["old"], m["new"]))
    return tuple(specs)
