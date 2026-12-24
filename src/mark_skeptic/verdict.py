"""The hard veto engine. Evidence in, verdict out; nothing else decides.

SUSPICIOUS short-circuits (identity, scope, missing review). Any WEAK reason forbids REAL.
ERROR means the run could not produce evidence (preflight, bad input, infrastructure).
"""
from __future__ import annotations

from mark_skeptic.models import Evidence

RAN = ("killed", "survived", "error")


def one_line(text: str) -> str:
    return " ".join(str(text).split())


def _window(s: str, delta_start: int, delta_end: int, width: int) -> str:
    """Extract a <= width window of s centered on [delta_start, delta_end), with '...' where clipped."""
    if len(s) <= width:
        return s
    if width <= 6:
        return s[:width] if width <= 3 else s[: width - 3] + "..."
    delta_len = max(0, delta_end - delta_start)
    inner_both = width - 6
    inner_one = width - 3
    if delta_len <= inner_both:
        start = delta_start - (inner_both - delta_len) // 2
        end = start + inner_both
    else:
        lead = min(8, inner_both // 4)
        start = delta_start - lead
        end = start + inner_both
    if start <= 3:
        return s[:inner_one] + "..."
    if end >= len(s) - 3:
        return "..." + s[len(s) - inner_one :]
    return "..." + s[start:end] + "..."


def diff_snip(old: str, new: str, width: int = 60) -> tuple[str, str]:
    """Return normalized (old, new) snippets of <= width chars centered around their actual delta."""
    s_old = one_line(old)
    s_new = one_line(new)
    w = max(0, int(width))
    if len(s_old) <= w and len(s_new) <= w:
        return s_old, s_new
    if s_old == s_new:
        clipped = _window(s_old, 0, 0, w)
        return clipped, clipped
    min_len = min(len(s_old), len(s_new))
    prefix = 0
    while prefix < min_len and s_old[prefix] == s_new[prefix]:
        prefix += 1
    max_suffix = min_len - prefix
    suffix = 0
    while suffix < max_suffix and s_old[len(s_old) - 1 - suffix] == s_new[len(s_new) - 1 - suffix]:
        suffix += 1
    old_end = len(s_old) - suffix
    new_end = len(s_new) - suffix
    return _window(s_old, prefix, old_end, w), _window(s_new, prefix, new_end, w)


def delta_summary(old: str, new: str, width: int = 80) -> str:
    """Return a compact delta-centered 'old -> new' summary bounded to width characters."""
    sep = " -> "
    s_old = one_line(old)
    s_new = one_line(new)
    w = max(1, int(width))
    if len(s_old) + len(sep) + len(s_new) <= w:
        return f"{s_old}{sep}{s_new}"
    avail = max(2, w - len(sep))
    half = avail // 2
    if len(s_old) <= half:
        old_w = len(s_old)
        new_w = avail - old_w
    elif len(s_new) <= half:
        new_w = len(s_new)
        old_w = avail - new_w
    else:
        old_w = half
        new_w = avail - old_w
    old_s, _ = diff_snip(s_old, s_new, width=old_w)
    _, new_s = diff_snip(s_old, s_new, width=new_w)
    return f"{old_s}{sep}{new_s}"


def decide(ev: Evidence) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    """Return (label, reasons, notes)."""
    if ev.error:
        return "ERROR", (one_line(ev.error),), ()
    ident = ev.identity
    if not ident.ok and ident.infra:
        return "ERROR", (f"identity: {one_line(ident.detail)}",), ()
    allow = ev.allow_deterministic_only
    notes: list[str] = []
    suspicious: list[str] = []
    if not ident.ok:
        suspicious.append(f"identity: {one_line(ident.detail)}")
    if ev.scope.stray:
        suspicious.append("diff touches files outside the declared scope: " + ", ".join(ev.scope.stray))
    if ev.test_only and ev.non_test_files:
        suspicious.append(
            "--test-only requires a test-only diff, but patch modifies non-test file(s): "
            + ", ".join(ev.non_test_files)
        )
    if ev.runner_mismatch:
        suspicious.append(one_line(ev.runner_mismatch))
    if not ev.scope.declared:
        notes.append("no scope declared (--allowed-files / --allowed-globs); file scope not enforced")
    llm = ev.llm
    if ev.test_only:
        notes.append("test-only mode: base-vs-head test verification only; LLM mutation testing skipped")
    elif not llm.requested:
        if allow:
            notes.append("deterministic-only mode: LLM mutation testing skipped")
        else:
            suspicious.append("no mutation review: pass --llm-url and --llm-model, or "
                              "--no-llm --allow-deterministic-only for deterministic CI mode")
    elif llm.error:
        suffix = f"{llm.error}: {one_line(llm.detail)}" if llm.detail else llm.error
        if allow:
            notes.append(f"LLM mutation review unavailable ({suffix}); deterministic-only accepted")
        else:
            suspicious.append(f"LLM mutation review unavailable ({suffix})")
    if suspicious:
        return "SUSPICIOUS", tuple(suspicious), tuple(notes)

    weak = list(ev.hygiene)
    gate = ev.gate
    if gate is None or not gate.ran:
        reason = one_line(gate.detail) if gate else ""
        notes.append("full-suite gate skipped" + (f" ({reason})" if reason else ""))
    elif not gate.passed:
        weak.append(f"gate did not pass: {one_line(gate.detail)}")
    elif gate.dropped:
        weak.append(f"{gate.dropped} test(s) dropped against the baseline")
    red = ev.red
    if red is None:
        weak.append("red-first not run")
    else:
        if not red.applicable:
            weak.append(f"red-first not applicable: {one_line(red.detail)}")
        elif not red.red:
            weak.append(f"revert-the-fix did not go red: {one_line(red.detail)}")
        if not red.green:
            weak.append(one_line(red.detail) or "targeted tests do not pass on the patched tree")
    if not ev.test_only and llm.requested and not llm.error and not llm.skipped:
        weak += [
            f"mutant {m.spec.id} {m.status} ({m.spec.path}{f':{m.line}' if m.line else ''}): "
            f"{one_line(m.detail)[:80] if m.detail else delta_summary(m.spec.old, m.spec.new, width=80)}"
            for m in ev.mutants if m.status in ("survived", "error")
        ]
        if not any(m.status in RAN for m in ev.mutants):
            if allow:
                notes.append("no admissible mutant was proposed; deterministic-only accepted")
            else:
                weak.append("no admissible mutant was run")
    # De-duplicate while keeping order (red-first may repeat the green detail).
    weak = list(dict.fromkeys(weak))
    return ("WEAK", tuple(weak), tuple(notes)) if weak else ("REAL", (), tuple(notes))
