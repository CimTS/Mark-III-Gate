"""Per-run LLM token-usage and latency telemetry, the JSONL token ledger and the read-only stats view.

Only counts are recorded: never prompts, replies, API keys, or endpoint URLs.
"""
from __future__ import annotations

import contextlib
import contextvars
import datetime
import errno
import json
import os
import stat
import statistics
from collections.abc import Iterator
from dataclasses import dataclass

from mark_skeptic.models import RunUsage

TOKEN_LOG_ENV = "MARK_SKEPTIC_TOKEN_LOG"
RECORD_FIELDS = ("ts_utc", "repo", "head_sha", "base_ref", "model", "api", "verdict", "mutants_proposed",
                 "mutants_killed", "calls", "prompt_tokens", "completion_tokens", "total_tokens", "elapsed_ms")
TOKEN_FIELDS = ("prompt_tokens", "completion_tokens", "total_tokens")
STAT_FIELDS = (*TOKEN_FIELDS, "elapsed_ms")
UNAVAILABLE = "unavailable"


def _count(value) -> int | None:
    """A provider token count: a non-negative int, else None (unavailable)."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _pair_total(prompt: int | None, completion: int | None, total: int | None) -> int | None:
    if total is None and prompt is not None and completion is not None:
        return prompt + completion
    return total


@dataclass(frozen=True)
class CallUsage:
    api: str
    prompt_tokens: int | None
    completion_tokens: int | None
    total_tokens: int | None
    elapsed_ms: int




def parse_usage(frame, api: str, wall_ms: int) -> CallUsage:
    """Token counts from one Ollama or OpenAI-compatible response frame; missing fields stay None."""
    prompt = completion = total = None
    if isinstance(frame, dict):
        if api == "ollama":
            prompt = _count(frame.get("prompt_eval_count"))
            completion = _count(frame.get("eval_count"))
        else:
            usage = frame.get("usage")
            if isinstance(usage, dict):
                prompt = _count(usage.get("prompt_tokens"))
                completion = _count(usage.get("completion_tokens"))
                total = _count(usage.get("total_tokens"))
    return CallUsage(api, prompt, completion, _pair_total(prompt, completion, total), max(0, int(wall_ms)))


_ACTIVE: contextvars.ContextVar[list[CallUsage] | None] = contextvars.ContextVar("mark_skeptic_usage", default=None)


@contextlib.contextmanager
def capture() -> Iterator[list[CallUsage]]:
    """Collect one CallUsage per LLM HTTP attempt made inside the block."""
    calls: list[CallUsage] = []
    token = _ACTIVE.set(calls)
    try:
        yield calls
    finally:
        _ACTIVE.reset(token)


def record_call(frame, api: str, wall_ms: float) -> None:
    calls = _ACTIVE.get()
    if calls is not None:
        calls.append(parse_usage(frame, api, round(wall_ms)))


def _sum_known(values: list[int | None]) -> int | None:
    if any(v is None for v in values):
        return None
    return sum(v for v in values if v is not None)


def aggregate(calls, *, api: str = "", model: str = "") -> RunUsage:
    calls = list(calls)
    if not calls:
        return RunUsage(0, 0, 0, 0, 0, api, model)
    return RunUsage(
        len(calls),
        _sum_known([c.prompt_tokens for c in calls]),
        _sum_known([c.completion_tokens for c in calls]),
        _sum_known([c.total_tokens for c in calls]),
        sum(c.elapsed_ms for c in calls),
        api,
        model,
    )


def _show(value) -> str:
    return UNAVAILABLE if value is None else str(value)


def summary_line(usage: RunUsage | None) -> str:
    u = usage if usage is not None else RunUsage()
    return (f"Token usage: calls={u.calls} prompt_tokens={_show(u.prompt_tokens)} "
            f"completion_tokens={_show(u.completion_tokens)} total_tokens={_show(u.total_tokens)} "
            f"elapsed_ms={_show(u.elapsed_ms)} model={u.model or '-'} api={u.api or '-'}")


def resolve_log_path(flag: str | None, env=os.environ.get) -> str | None:
    """CLI flag wins over MARK_SKEPTIC_TOKEN_LOG; empty values count as unset."""
    if flag:
        return flag
    value = env(TOKEN_LOG_ENV)
    return value or None


def utc_now() -> str:
    return datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class TokenLogError(Exception):
    """The ledger target was rejected or could not be written; carries a bounded reason only."""


def _open_regular(path: str, flags: int, mode: int = 0o644) -> int:
    try:
        fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, mode)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise TokenLogError("symlink target rejected") from None
        raise TokenLogError(errno.errorcode.get(exc.errno or 0, type(exc).__name__)) from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise TokenLogError("non-regular target rejected")
    except BaseException:
        os.close(fd)
        raise
    return fd


def append_record(path: str, record: dict) -> None:
    """Append one JSON line under an exclusive lock. Raises TokenLogError; never follows a symlink."""
    import fcntl

    line = (json.dumps({k: record.get(k) for k in RECORD_FIELDS}, sort_keys=False) + "\n").encode()
    fd = _open_regular(path, os.O_RDWR | os.O_APPEND | os.O_CREAT)  # RDWR: the tail check reads the last byte
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        size = os.fstat(fd).st_size
        if size:
            tail = os.pread(fd, 1, size - 1)
            if tail != b"\n":
                line = b"\n" + line
        view = memoryview(line)
        while view:
            written = os.write(fd, view)
            view = view[written:]
    except OSError as exc:
        raise TokenLogError(errno.errorcode.get(exc.errno or 0, type(exc).__name__)) from None
    finally:
        os.close(fd)


def read_records(path: str, last: int | None = None) -> tuple[list[dict], int]:
    """Read ledger records without modifying the file; returns (records, malformed line count)."""
    fd = _open_regular(path, os.O_RDONLY)
    try:
        with os.fdopen(fd, "rb", closefd=False) as fh:
            raw = fh.read()
    except OSError as exc:
        raise TokenLogError(errno.errorcode.get(exc.errno or 0, type(exc).__name__)) from None
    finally:
        os.close(fd)
    lines = [ln for ln in raw.decode("utf-8", errors="replace").splitlines() if ln.strip()]
    if last is not None:
        lines = lines[-last:]
    records: list[dict] = []
    malformed = 0
    for ln in lines:
        try:
            rec = json.loads(ln)
        except ValueError:
            malformed += 1
            continue
        if not isinstance(rec, dict) or not isinstance(rec.get("verdict"), str):
            malformed += 1
            continue
        bad_number = any(rec.get(f) is not None and _count(rec.get(f)) is None for f in STAT_FIELDS)
        if bad_number or not isinstance(rec.get("model", ""), str) or not isinstance(rec.get("api", ""), str):
            malformed += 1
            continue
        records.append(rec)
    return records, malformed


def _stats(values: list) -> dict:
    known = [v for v in values if v is not None]
    if not known:
        return {"total": None, "avg": None, "median": None, "known": 0}
    median = statistics.median(known)
    return {"total": sum(known), "avg": round(sum(known) / len(known), 3),
            "median": float(median), "known": len(known)}


def summarize(records: list[dict]) -> list[dict]:
    groups: dict[tuple[str, str], list[dict]] = {}
    for rec in records:
        groups.setdefault((rec.get("model") or "", rec.get("api") or ""), []).append(rec)
    out = []
    for (model, api), rows in sorted(groups.items()):
        passed = sum(1 for r in rows if r.get("verdict") == "REAL")
        g = {"model": model, "api": api, "runs": len(rows), "passed": passed, "failed": len(rows) - passed}
        for f in STAT_FIELDS:
            g[f] = _stats([r.get(f) for r in rows])
        out.append(g)
    return out


def render_stats(groups: list[dict], malformed: int, records: int) -> str:
    lines = [f"Token usage stats: records={records} malformed_lines={malformed}"]
    for g in groups:
        lines.append(f"model={g['model'] or '-'} api={g['api'] or '-'} runs={g['runs']} "
                     f"passed={g['passed']} failed={g['failed']}")
        for f in STAT_FIELDS:
            s = g[f]
            lines.append(f"  {f}: total={_show(s['total'])} avg={_show(s['avg'])} "
                         f"median={_show(s['median'])} known={s['known']}")
    return "\n".join(lines) + "\n"
