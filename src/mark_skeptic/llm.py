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

from mark_skeptic import scope, token_usage
from mark_skeptic.models import MAX_MUTANTS, MutantSpec

LLM_TIMEOUT = 300
LLM_TRANSPORT_RETRIES = 1
LLM_RETRY_BACKOFF = 1.0
_TRANSIENT_HTTP_CODES = frozenset({408, 429, 500, 502, 503, 504})
MAX_DIFF_CHARS = 60000
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
API_KEY_ENV = "MARK_SKEPTIC_LLM_API_KEY"
NUM_CTX_ENV = "MARK_SKEPTIC_LLM_NUM_CTX"
APIS = ("auto", "ollama", "openai")

_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@")
_SLASH_ONLY_COMMENT_EXTS = frozenset({
    ".js", ".mjs", ".cjs", ".jsx", ".ts", ".mts", ".cts", ".tsx",
    ".c", ".h", ".cc", ".cpp", ".cxx", ".hh", ".hpp", ".hxx", ".inl", ".m", ".mm",
    ".rs", ".go", ".java", ".kt", ".kts", ".scala", ".groovy", ".gradle",
    ".cs", ".swift", ".dart", ".zig", ".php",
    ".css", ".scss", ".less", ".sass", ".glsl", ".wgsl", ".hlsl", ".gdshader",
    ".proto", ".jsonc", ".v", ".sv", ".sol",
})
_BLOCK_ONLY_COMMENT_EXTS = frozenset({".css"})
_CPP_PROD_EXTS = frozenset({".cpp", ".cc", ".cxx", ".c", ".h", ".hpp", ".inl"})
_CPP_MUTANT_GUIDANCE = (
    "C/C++ mutation rules:\n"
    "- Focus on boundary (> vs >=, < vs <=, off-by-one), clamp, sign, unit, state-update, "
    "wrong-variable, and event-order defects.\n"
    "- NEVER introduce undefined behavior, uninitialized reads, infinite loops, function signature/API "
    "changes, reflection macro edits, build-flag edits, or #include edits.\n"
)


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


def mutant_prompt(max_items: int = MAX_MUTANTS, *, include_cpp_guidance: bool = False) -> str:
    """Build the mutant proposal prompt with a dynamic mutant ceiling."""
    cap = max(1, int(max_items))
    schema = mutant_schema(cap)
    cpp_block = _CPP_MUTANT_GUIDANCE if include_cpp_guidance else ""
    return (
        f"You are a mutation tester. From this diff propose ONLY the highest-impact single-edit behavioural "
        f"mutants of the PRODUCTION code it adds or changes (never test files): at least 1 and at most {cap}; "
        "fewer is better — NEVER pad the list, and never return an empty list when production code changed.\n"
        "Each mutant gives a repository-relative file path, an exact 'old' snippet that occurs exactly once in "
        "that file after the patch and lies on a line the patch added or changed, and a behaviour-changing 'new' "
        "snippet that breaks the changed logic directly (for example: invert a condition, swap an operator, replace a "
        "lookup/argument/return value with null/empty/wrong value, or revert a fixed call to the buggy call). "
        "If a changed line repeats elsewhere in the file (for example repeated config keys, sections, table rows, "
        "or switch cases), include enough adjacent unchanged surrounding lines in 'old' and repeat them verbatim "
        "in 'new' so 'old' matches exactly once. "
        "Keep the file syntactically valid.\n"
        "The production code may be in any language (for example Python, JavaScript, TypeScript, GDScript, C#, CSS, "
        "Go or Rust); never propose mutants of test files or lockfiles.\n"
        "NEVER propose semantically equivalent or unkillable mutants, including:\n"
        "- comment-only, formatting, or whitespace-only edits;\n"
        "- redundant guards, no-op early returns, or equivalent path/string-joining/formatting idioms "
        '(e.g. path_join(b) vs a + "/" + b, % vs format, trim_suffix);\n'
        "- guard sub-clauses when the immediately following check enforces the same condition with an identical "
        'return value, status or exception (e.g. sub.endswith("/") then any(not p for p in sub.split("/")));\n'
        "- mutations to dead or unreachable fallback branches;\n"
        "- changes to default initializers that are unconditionally overwritten before first read;\n"
        "- bijective transforms inside equality-only cache, invalidation, or hash keys (e.g. x -> x + 1 in a "
        "serialized signature tuple; to test whether a key term matters, remove it or replace it with a constant "
        "such as 0 or \"\"), or fallback tweaks whose values collapse to the same downstream bucket.\n"
        + cpp_block
        + "Answer with JSON only, matching this schema: " + json.dumps(schema) + "\n\nDIFF:\n"
    )


MUTANT_PROMPT = mutant_prompt(MAX_MUTANTS)


def _diff_has_cpp_prod(diff: str, *, runner: str = "auto", test_globs: Sequence[str] = ()) -> bool:
    multilang = runner != "pytest"
    for line in diff.splitlines():
        if not line.startswith("+++ "):
            continue
        path = _parse_diff_path(line[4:])
        if not path or scope.is_lockfile(path) or scope.is_test_file(path, multilang=multilang, test_globs=test_globs):
            continue
        if PurePosixPath(path).suffix.lower() in _CPP_PROD_EXTS:
            return True
    return False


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


def _has_unified_hunks(diff: str) -> bool:
    return any(_HUNK_HEADER_RE.match(line) for line in diff.splitlines())


def effective_max_mutants(
    diff: str,
    max_mutants: int = MAX_MUTANTS,
    *,
    runner: str = "auto",
    test_globs: Sequence[str] = (),
) -> int:
    """Scale the mutant cap naturally to changed production lines."""
    ceiling = max(1, int(max_mutants))
    if not _has_unified_hunks(diff):
        return ceiling
    prod_lines = count_changed_prod_lines(diff, runner=runner, test_globs=test_globs)
    if prod_lines <= 0:
        return min(ceiling, 1)
    return max(1, min(ceiling, prod_lines))


def _trim_on_newline(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text.rfind("\n", 0, limit)
    if cut != -1:
        return text[: cut + 1]
    return text[:limit]


def _split_file_sections(diff: str) -> list[str]:
    lines = diff.splitlines(keepends=True)
    if not lines:
        return []
    has_git_hdr = any(line.startswith("diff --git ") for line in lines)
    sections: list[str] = []
    cur: list[str] = []
    in_hunk = False
    for idx, line in enumerate(lines):
        if has_git_hdr:
            is_boundary = line.startswith("diff --git ")
        else:
            is_boundary = (
                line.startswith("--- ")
                and idx + 1 < len(lines)
                and lines[idx + 1].startswith("+++ ")
                and (not in_hunk or idx + 2 >= len(lines) or _HUNK_HEADER_RE.match(lines[idx + 2]) is not None)
            )
        if is_boundary and cur:
            sections.append("".join(cur))
            cur = [line]
            in_hunk = False
            continue
        cur.append(line)
        if _HUNK_HEADER_RE.match(line):
            in_hunk = True
    if cur:
        sections.append("".join(cur))
    return sections


def _split_oversized_file(section: str, limit: int) -> list[str]:
    if len(section) <= limit:
        return [section]
    lines = section.splitlines(keepends=True)
    hunk_starts = [i for i, line in enumerate(lines) if _HUNK_HEADER_RE.match(line)]
    if not hunk_starts:
        return [_trim_on_newline(section, limit)]
    header = "".join(lines[: hunk_starts[0]])
    hunks = [
        "".join(lines[s:e])
        for s, e in zip(hunk_starts, [*hunk_starts[1:], len(lines)])
    ]
    out: list[str] = []
    cur = header
    has_hunk = False
    for hunk in hunks:
        if has_hunk and len(cur) + len(hunk) <= limit:
            cur += hunk
            continue
        if has_hunk:
            out.append(cur)
            cur = header
            has_hunk = False
        candidate = header + hunk
        if len(candidate) <= limit:
            cur = candidate
            has_hunk = True
        else:
            out.append(_trim_on_newline(candidate, limit))
    if has_hunk:
        out.append(cur)
    return out


def _split_diff_chunks(diff: str, max_chars: int = MAX_DIFF_CHARS) -> list[str]:
    """Split a diff into <= max_chars chunks along whole-file and hunk boundaries."""
    limit = max(1, int(max_chars))
    if len(diff) <= limit:
        return [diff]
    units: list[str] = []
    for section in _split_file_sections(diff):
        units.extend(_split_oversized_file(section, limit))
    chunks: list[str] = []
    cur = ""
    for unit in units:
        if not cur:
            cur = unit
            continue
        joiner = "" if cur.endswith("\n") else "\n"
        if len(cur) + len(joiner) + len(unit) <= limit:
            cur = cur + joiner + unit
        else:
            chunks.append(cur)
            cur = unit
    if cur:
        chunks.append(cur)
    return chunks or [_trim_on_newline(diff, limit)]


def _allocate_chunk_caps(weights: Sequence[int], total_cap: int) -> list[int]:
    """Distribute total_cap across chunks proportionally to weights, guaranteeing >=1 for active chunks."""
    n = len(weights)
    if n == 0 or total_cap <= 0:
        return [0] * n
    alloc = [0] * n
    active = [i for i, w in enumerate(weights) if w > 0]
    eff_weights = list(weights)
    if not active:
        active = list(range(n))
        eff_weights = [1] * n
    if len(active) >= total_cap:
        chosen = sorted(active, key=lambda i: (-eff_weights[i], i))[:total_cap]
        for i in chosen:
            alloc[i] = 1
        return alloc
    for i in active:
        alloc[i] = 1
    remaining = total_cap - len(active)
    if remaining <= 0:
        return alloc
    total_w = sum(eff_weights[i] for i in active)
    remainders: list[tuple[int, int, int]] = []
    for i in active:
        q, r = divmod(remaining * eff_weights[i], total_w)
        alloc[i] += q
        remainders.append((-r, -eff_weights[i], i))
    leftover = total_cap - sum(alloc)
    remainders.sort()
    for _, _, i in remainders[:leftover]:
        alloc[i] += 1
    return alloc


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


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, f"Redirect blocked ({msg})", headers, fp)


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler)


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


def _read_bounded(resp, limit: int = MAX_RESPONSE_BYTES) -> bytes | str:
    try:
        raw = resp.read(limit + 1)
    except TypeError:
        raw = resp.read()
    if len(raw) > limit:
        raise LlmError("oversized LLM response", "llm_invalid")
    return raw


def chat(prompt: str, schema: dict, url: str, model: str, *, api: str = "auto",
         timeout: float = LLM_TIMEOUT, api_key: str | None = None, opener=None,
         retries: int = LLM_TRANSPORT_RETRIES, retry_backoff: float = LLM_RETRY_BACKOFF,
         num_ctx: int | None = None, _sleep=time.sleep) -> dict:
    """One deterministic (temperature 0, seed 0) JSON completion."""
    if not model:
        raise LlmError("an LLM model name is required", "llm_config")
    kind = detect_api(url, api)
    target = endpoint(url, kind)
    messages = [{"role": "user", "content": prompt}]
    if kind == "ollama":
        options = {"temperature": 0, "seed": 0}
        if num_ctx is not None and int(num_ctx) > 0:
            options["num_ctx"] = int(num_ctx)
        payload = {"model": model, "stream": False, "think": False, "format": schema,
                   "options": options, "messages": messages}
    else:
        payload = {"model": model, "stream": False, "temperature": 0, "seed": 0, "messages": messages,
                   "response_format": {"type": "json_object"}}
    headers = {"Content-Type": "application/json"}
    key = api_key if api_key is not None else os.environ.get(API_KEY_ENV, "")
    if key:
        headers["Authorization"] = f"Bearer {key}"
    max_retries = max(0, retries)
    open_fn = opener or _NO_REDIRECT_OPENER.open
    for attempt in range(max_retries + 1):
        req = urllib.request.Request(target, data=json.dumps(payload).encode(), headers=headers, method="POST")
        started = time.monotonic()
        frame = None
        try:
            with open_fn(req, timeout=timeout) as resp:
                raw = _read_bounded(resp, MAX_RESPONSE_BYTES)
                frame = json.loads(raw, object_pairs_hook=_unique)
            if kind == "ollama":
                content = frame["message"]["content"]
            else:
                content = frame["choices"][0]["message"]["content"]
            if not isinstance(content, str):
                raise TypeError("content is not a string")
            return _content_json(content)
        except LlmError:
            raise
        except (urllib.error.URLError, http.client.HTTPException, OSError) as exc:
            if attempt < max_retries and _is_transient_transport_error(exc):
                if retry_backoff > 0:
                    _sleep(retry_backoff)
                continue
            detail = _sanitize_transport_error(exc)
            raise LlmError(f"LLM transport failed ({detail})", "llm_transport", detail=detail) from exc
        except (ValueError, KeyError, TypeError, IndexError, AttributeError, RecursionError) as exc:
            raise LlmError("invalid LLM response", "llm_invalid") from exc
        finally:
            # Exactly one telemetry entry per HTTP attempt, whether it succeeded or failed.
            token_usage.record_call(frame, kind, (time.monotonic() - started) * 1000)
    raise LlmError("LLM transport failed", "llm_transport")


def propose_mutants(
    diff: str,
    url: str,
    model: str,
    *,
    max_mutants: int = MAX_MUTANTS,
    runner: str = "auto",
    test_globs: Sequence[str] = (),
    num_ctx: int | None = None,
    retry_feedback: str = "",
    **kwargs,
) -> tuple[MutantSpec, ...]:
    cap = effective_max_mutants(diff, max_mutants=max_mutants, runner=runner, test_globs=test_globs)
    feedback_block = f"RETRY FEEDBACK:\n{retry_feedback.strip()}\n\n" if retry_feedback.strip() else ""
    chunks = _split_diff_chunks(diff, MAX_DIFF_CHARS)
    if len(chunks) == 1:
        schema = mutant_schema(cap)
        prompt = mutant_prompt(
            cap,
            include_cpp_guidance=_diff_has_cpp_prod(chunks[0], runner=runner, test_globs=test_globs),
        )
        data = chat(prompt + feedback_block + chunks[0], schema, url, model, num_ctx=num_ctx, **kwargs)
        items = data.get("mutants")
        if not isinstance(items, list):
            raise LlmError("mutant reply outside schema", "llm_invalid")
        specs = []
        for m in items[:cap]:
            if isinstance(m, dict) and all(isinstance(m.get(k), str) for k in ("path", "old", "new")):
                specs.append(MutantSpec(f"m{len(specs) + 1}", m["path"], m["old"], m["new"]))
        return tuple(specs)

    weights = [count_changed_prod_lines(chunk, runner=runner, test_globs=test_globs) for chunk in chunks]
    sub_caps = _allocate_chunk_caps(weights, cap)
    specs: list[MutantSpec] = []
    seen: set[tuple[str, str, str]] = set()
    for chunk, sub_cap in zip(chunks, sub_caps):
        if sub_cap <= 0 or len(specs) >= cap:
            continue
        schema = mutant_schema(sub_cap)
        prompt = mutant_prompt(
            sub_cap,
            include_cpp_guidance=_diff_has_cpp_prod(chunk, runner=runner, test_globs=test_globs),
        )
        data = chat(prompt + feedback_block + chunk, schema, url, model, num_ctx=num_ctx, **kwargs)
        items = data.get("mutants")
        if not isinstance(items, list):
            raise LlmError("mutant reply outside schema", "llm_invalid")
        added = 0
        for m in items:
            if added >= sub_cap or len(specs) >= cap:
                break
            if isinstance(m, dict) and all(isinstance(m.get(k), str) for k in ("path", "old", "new")):
                key = (m["path"], m["old"], m["new"])
                if key in seen:
                    continue
                seen.add(key)
                specs.append(MutantSpec(f"m{len(specs) + 1}", m["path"], m["old"], m["new"]))
                added += 1
    return tuple(specs)
