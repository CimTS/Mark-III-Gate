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
from collections.abc import Sequence
from pathlib import PurePosixPath

from mark_skeptic import scope
from mark_skeptic.models import MutantSpec

LLM_TIMEOUT = 300
LLM_TRANSPORT_RETRIES = 1
LLM_RETRY_BACKOFF = 1.0
_TRANSIENT_HTTP_CODES = frozenset({408, 429, 500, 502, 503, 504})
MAX_DIFF_CHARS = 60000
MAX_MUTANTS = 12
API_KEY_ENV = "MARK_SKEPTIC_LLM_API_KEY"
APIS = ("auto", "ollama", "openai")

_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@")
_SLASH_ONLY_COMMENT_EXTS = frozenset({
    ".js", ".mjs", ".cjs", ".jsx", ".ts", ".mts", ".cts", ".tsx",
    ".c", ".h", ".cc", ".cpp", ".cxx", ".hh", ".hpp", ".hxx", ".m", ".mm",
    ".rs", ".go", ".java", ".kt", ".kts", ".scala", ".groovy", ".gradle",
    ".cs", ".swift", ".dart", ".zig", ".php",
    ".css", ".scss", ".less", ".sass", ".glsl", ".wgsl", ".hlsl", ".gdshader",
    ".proto", ".jsonc", ".v", ".sv", ".sol",
})
_BLOCK_ONLY_COMMENT_EXTS = frozenset({".css"})


def mutant_schema(max_items: int = MAX_MUTANTS) -> dict:
    """Build the JSON schema for mutant proposals bounded by max_items."""
    return {
        "type": "object",
        "required": ["mutants"],
        "properties": {
            "mutants": {
                "type": "array",
                "minItems": 1,
                "maxItems": max(1, int(max_items)),
                "items": {
                    "type": "object",
                    "required": ["path", "old", "new"],
                    "properties": {
                        "path": {"type": "string"},
                        "old": {"type": "string"},
                        "new": {"type": "string"},
                    },
                },
            }
        },
    }


MUTANT_SCHEMA = mutant_schema(MAX_MUTANTS)


def mutant_prompt(max_items: int = MAX_MUTANTS) -> str:
    """Build the mutant proposal prompt with a dynamic mutant ceiling."""
    cap = max(1, int(max_items))
    schema = mutant_schema(cap)
    return (
        f"You are a mutation tester. From this diff propose ONLY the highest-impact single-edit behavioural "
        f"mutants of the PRODUCTION code it adds or changes (never test files): at least 1 and at most {cap}; "
        "fewer is better — NEVER pad the list, and never return an empty list when production code changed.\n"
        "Each mutant gives a repository-relative file path, an exact 'old' snippet that occurs exactly once in "
        "that file after the patch and lies on a line the patch added or changed, and a behaviour-changing 'new' "
        "snippet that breaks the changed logic directly (for example: invert a condition, swap an operator, replace a "
        "lookup/argument/return value with null/empty/wrong value, or revert a fixed call to the buggy call). "
        "Keep the file syntactically valid.\n"
        "The production code may be in any language (for example Python, JavaScript, TypeScript, GDScript, C#, CSS, "
        "Go or Rust); never propose mutants of test files or lockfiles.\n"
        "NEVER propose semantically equivalent or unkillable mutants, including:\n"
        "- comment-only, formatting, or whitespace-only edits;\n"
        "- redundant guards, no-op early returns, or equivalent path/string-joining/formatting idioms "
        '(e.g. path_join(b) vs a + "/" + b, % vs format, trim_suffix);\n'
        "- mutations to dead or unreachable fallback branches;\n"
        "- changes to default initializers that are unconditionally overwritten before first read.\n"
        "Answer with JSON only, matching this schema: " + json.dumps(schema) + "\n\nDIFF:\n"
    )


MUTANT_PROMPT = mutant_prompt(MAX_MUTANTS)


def _parse_diff_path(header_rest: str) -> str | None:
    raw = header_rest.split("\t", 1)[0].strip()
    if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
        raw = raw[1:-1]
    if not raw or raw == "/dev/null":
        return None
    raw = raw.removeprefix("b/")
    return scope.normalize(raw)


_SINGLE_QUOTE_STRING_EXTS = frozenset({
    ".js", ".mjs", ".cjs", ".jsx", ".ts", ".mts", ".cts", ".tsx",
    ".php", ".dart", ".groovy", ".gradle", ".css", ".scss", ".less", ".sass",
})
_BACKTICK_STRING_EXTS = frozenset({
    ".js", ".mjs", ".cjs", ".jsx", ".ts", ".mts", ".cts", ".tsx", ".go",
})


def _scan_diff_line(content: str, ext: str, in_block_comment: bool) -> tuple[bool, bool]:
    """Return (has_non_comment_code, next_in_block_comment) for one diff line."""
    block_comment = (ext in _SLASH_ONLY_COMMENT_EXTS) or (ext == "")
    slash_comment = (ext in _SLASH_ONLY_COMMENT_EXTS and ext not in _BLOCK_ONLY_COMMENT_EXTS) or (ext == "")
    hash_comment = ext not in _SLASH_ONLY_COMMENT_EXTS
    single_quote_string = ext in _SINGLE_QUOTE_STRING_EXTS
    backtick_string = ext in _BACKTICK_STRING_EXTS
    s = content.strip()
    if not s:
        return False, in_block_comment
    has_code = False
    i = 0
    n = len(s)
    while i < n:
        if in_block_comment:
            end = s.find("*/", i)
            if end == -1:
                return has_code, True
            in_block_comment = False
            i = end + 2
            continue
        ch = s[i]
        if ch.isspace():
            i += 1
            continue
        if block_comment and s[i:i + 2] == "/*":
            in_block_comment = True
            i += 2
            continue
        if block_comment and not has_code and s[i:i + 2] == "*/":
            i += 2
            continue
        if slash_comment and s[i:i + 2] == "//":
            break
        if hash_comment and ch == "#" and not has_code:
            break
        has_code = True
        if not block_comment:
            return True, False
        if ch == '"' or (ch == "'" and single_quote_string) or (ch == "`" and backtick_string):
            quote = ch
            no_escape = quote == "`" and ext == ".go"
            j = i + 1
            while j < n:
                if not no_escape and s[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if s[j] == quote:
                    j += 1
                    break
                j += 1
            i = j
            continue
        i += 1
    return has_code, in_block_comment


def count_changed_prod_lines(
    diff: str,
    *,
    runner: str = "auto",
    test_globs: Sequence[str] = (),
) -> int:
    """Count added/changed non-blank, non-comment production lines in a unified diff."""
    multilang = runner != "pytest"
    lines = diff.splitlines()
    total = 0
    in_hunk = False
    in_binary = False
    in_block_comment = False
    include_file = True
    current_ext = ""
    for idx, line in enumerate(lines):
        if line.startswith("diff --git "):
            in_hunk = False
            in_binary = False
            in_block_comment = False
            include_file = False
            current_ext = ""
            continue
        if (
            line.startswith("--- ")
            and idx + 1 < len(lines)
            and lines[idx + 1].startswith("+++ ")
            and (not in_hunk or idx + 2 >= len(lines) or _HUNK_HEADER_RE.match(lines[idx + 2]) is not None)
        ):
            in_hunk = False
            in_binary = False
            in_block_comment = False
            include_file = False
            current_ext = ""
            continue
        if not in_hunk:
            if line.startswith("+++ "):
                path = _parse_diff_path(line[4:])
                if path is None:
                    include_file = False
                    current_ext = ""
                else:
                    include_file = (
                        not scope.is_lockfile(path)
                        and not scope.is_test_file(path, multilang=multilang, test_globs=test_globs)
                    )
                    current_ext = PurePosixPath(path).suffix.lower()
                in_binary = False
                in_block_comment = False
                continue
            if line.startswith("Binary files ") or line == "GIT binary patch":
                in_binary = True
                include_file = False
                in_block_comment = False
                continue
        if _HUNK_HEADER_RE.match(line):
            if not in_binary:
                in_hunk = True
                in_block_comment = False
            continue
        if not in_hunk or not include_file:
            continue
        if line.startswith("+"):
            has_code, in_block_comment = _scan_diff_line(line[1:], current_ext, in_block_comment)
            if has_code:
                total += 1
        elif line.startswith(" "):
            _, in_block_comment = _scan_diff_line(line[1:], current_ext, in_block_comment)
    return total


def effective_max_mutants(
    diff: str,
    max_mutants: int = MAX_MUTANTS,
    *,
    runner: str = "auto",
    test_globs: Sequence[str] = (),
) -> int:
    """Scale the mutant cap naturally to changed production lines; fall back to max_mutants if 0."""
    ceiling = max(1, int(max_mutants))
    prod_lines = count_changed_prod_lines(diff, runner=runner, test_globs=test_globs)
    if not prod_lines:
        return ceiling
    return max(1, min(ceiling, max(2, prod_lines)))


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
        payload = {"model": model, "stream": False, "think": False, "format": schema,
                   "options": {"temperature": 0, "seed": 0}, "messages": messages}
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


def propose_mutants(
    diff: str,
    url: str,
    model: str,
    *,
    max_mutants: int = MAX_MUTANTS,
    runner: str = "auto",
    test_globs: Sequence[str] = (),
    **kwargs,
) -> tuple[MutantSpec, ...]:
    bounded = diff[:MAX_DIFF_CHARS]
    cap = effective_max_mutants(bounded, max_mutants=max_mutants, runner=runner, test_globs=test_globs)
    schema = mutant_schema(cap)
    prompt = mutant_prompt(cap)
    data = chat(prompt + bounded, schema, url, model, **kwargs)
    items = data.get("mutants")
    if not isinstance(items, list):
        raise LlmError("mutant reply outside schema", "llm_invalid")
    specs = []
    for m in items[:cap]:
        if isinstance(m, dict) and all(isinstance(m.get(k), str) for k in ("path", "old", "new")):
            specs.append(MutantSpec(f"m{len(specs) + 1}", m["path"], m["old"], m["new"]))
    return tuple(specs)
