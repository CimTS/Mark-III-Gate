"""Deterministic markdown verdict report plus a sha256 sidecar.

The report holds no timestamps, local paths, hostnames or raw tool output, so the same
evidence always renders the same bytes and the same digest.
"""
from __future__ import annotations

import hashlib
import tempfile
from pathlib import Path

from mark_skeptic import DISPLAY_NAME, __version__, token_usage
from mark_skeptic.models import Report
from mark_skeptic.verdict import diff_snip, one_line

NO_SHA = "unknown"


def render(report: Report) -> str:
    ev = report.evidence
    ident = ev.identity
    lines = [f"# {DISPLAY_NAME} verdict", "",
             f"Reviewer: {DISPLAY_NAME} (mark-skeptic {__version__})",
             f"VERDICT: {report.label}",
             f"Base: {ident.base or NO_SHA}",
             f"Head: {ident.head or NO_SHA}",
             f"Tree: {ident.tree or NO_SHA}"]
    if ev.test_only:
        lines.append("Mode: test-only")
    lines += ["", "## Findings"]
    lines += [f"- {one_line(r)}" for r in report.reasons] or ["- all deterministic checks passed"]
    if report.notes:
        lines += ["", "## Notes"] + [f"- {one_line(n)}" for n in report.notes]
    lines += ["", "## Evidence"]
    if ident.changed:
        lines.append(f"Changed files ({len(ident.changed)}): " + ", ".join(ident.changed))
    sc = ev.scope
    lines.append("Scope: not declared" if not sc.declared
                 else f"Scope: enforced, {len(sc.stray)} file(s) outside")
    red = ev.red
    if red is None:
        lines.append("Red-first: not run")
    elif ev.test_only:
        if not red.applicable:
            lines.append(
                f"Red-first (test-only): not applicable; head run {'passed' if red.green else 'did not pass'}"
            )
        else:
            lines.append(
                f"Red-first (test-only): base outcome {red.reverted_outcome or 'none'}; "
                f"head run {'passed' if red.green else 'did not pass'} ({red.cases} case(s))"
            )
    elif not red.applicable:
        lines.append(f"Red-first: not applicable; restored run {'passed' if red.green else 'did not pass'}")
    else:
        lines.append(f"Red-first: reverted outcome {red.reverted_outcome or 'none'}; "
                     f"restored run {'passed' if red.green else 'did not pass'} ({red.cases} case(s))")
    gate = ev.gate
    if gate is None or not gate.ran:
        lines.append("Gate: skipped")
    else:
        lines.append(f"Gate: {'PASS' if gate.passed else 'FAIL'} ({one_line(gate.detail)})")
    llm = ev.llm
    if llm.requested and sc.stray and red is None and gate is None:
        lines.append("LLM: skipped (scope violation)")
    elif ev.test_only and llm.skipped:
        lines.append(f"LLM: skipped ({one_line(llm.skipped)})")
    elif not llm.requested:
        lines.append("LLM: not used")
    elif llm.skipped:
        lines.append(f"LLM: skipped ({one_line(llm.skipped)})")
    else:
        err = f"{llm.error}: {one_line(llm.detail)}" if (llm.error and llm.detail) else llm.error
        lines.append(f"LLM: {llm.api or 'auto'} model {one_line(llm.model)}"
                     + (f" ({err})" if err else ""))
    lines.append(one_line(token_usage.summary_line(ev.usage)))
    if ev.mutants:
        counts = {s: sum(1 for m in ev.mutants if m.status == s)
                  for s in ("killed", "survived", "error", "invalid", "trivial")}
        ran = counts["killed"] + counts["survived"] + counts["error"]
        lines.append(f"Mutants: {counts['killed']}/{ran} killed "
                     f"({counts['survived']} survived, {counts['error']} error, "
                     f"{counts['invalid']} invalid, {counts['trivial']} trivial)")
        for m in ev.mutants:
            extra = f" [{one_line(m.detail)}]" if m.detail else ""
            old_s, new_s = diff_snip(m.spec.old, m.spec.new, width=60)
            lines.append(f"- {m.spec.id} {m.status} {one_line(m.spec.path)}: "
                         f"{old_s!r} -> {new_s!r}{extra}")
    return "\n".join(lines) + "\n"


def report_name(report: Report) -> str:
    head = report.evidence.identity.head
    return f"mark-verdict-{head[:8] if head else NO_SHA}.md"


def write_report(report: Report, out: Path) -> tuple[Path, str]:
    """Stage both files, then publish the report last. Readers must check its digest."""
    data = render(report).encode()
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.is_dir():
        raise IsADirectoryError(out)
    digest = hashlib.sha256(data).hexdigest()
    # A failed sidecar write must not publish a new verdict. Each rename is
    # atomic on this filesystem, but the pair is not one atomic operation.
    with tempfile.TemporaryDirectory(dir=out.parent, prefix=".mark-report-") as staging:
        body = Path(staging) / "report"
        sidecar = Path(staging) / "checksum"
        body.write_bytes(data)
        sidecar.write_text(f"{digest}  {out.name}\n", encoding="utf-8")
        sidecar.replace(out.with_name(out.name + ".sha256"))
        body.replace(out)
    return out, digest
