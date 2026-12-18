"""The hard veto engine. Evidence in, verdict out; nothing else decides.

SUSPICIOUS short-circuits (identity, scope, missing review). Any WEAK reason forbids REAL.
ERROR means the run could not produce evidence (preflight, bad input, infrastructure).
"""
from __future__ import annotations

from mark_skeptic.models import Evidence

RAN = ("killed", "survived", "error")


def one_line(text: str) -> str:
    return " ".join(str(text).split())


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
    if not ev.scope.declared:
        notes.append("no scope declared (--allowed-files / --allowed-globs); file scope not enforced")
    llm = ev.llm
    if not llm.requested:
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

    weak: list[str] = []
    gate = ev.gate
    if gate is None or not gate.ran:
        notes.append("full-suite gate skipped (--no-gate)")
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
    if llm.requested and not llm.error and not llm.skipped:
        weak += [f"mutant {m.spec.id} {m.status} ({m.spec.path}): {one_line(m.detail or m.spec.new)[:80]}"
                 for m in ev.mutants if m.status in ("survived", "error")]
        if not any(m.status in RAN for m in ev.mutants):
            if allow:
                notes.append("no admissible mutant was proposed; deterministic-only accepted")
            else:
                weak.append("no admissible mutant was run")
    # De-duplicate while keeping order (red-first may repeat the green detail).
    weak = list(dict.fromkeys(weak))
    return ("WEAK", tuple(weak), tuple(notes)) if weak else ("REAL", (), tuple(notes))
