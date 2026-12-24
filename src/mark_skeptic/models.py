"""Immutable evidence records. Only verdict.decide() turns evidence into a verdict."""
from __future__ import annotations

from dataclasses import dataclass, field

LABELS = ("REAL", "WEAK", "SUSPICIOUS", "ERROR")
EXIT_CODES = {"REAL": 0, "WEAK": 1, "SUSPICIOUS": 2, "ERROR": 3}
MAX_MUTANTS = 12


@dataclass(frozen=True)
class IdentityResult:
    ok: bool
    base: str = ""
    head: str = ""
    tree: str = ""
    changed: tuple[str, ...] = ()
    detail: str = ""
    infra: bool = False  # True: bad input or infrastructure (exit 3), not evidence about the patch


@dataclass(frozen=True)
class ScopeResult:
    declared: bool
    stray: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.stray


@dataclass(frozen=True)
class GateResult:
    ran: bool
    passed: bool = False
    dropped: int = 0
    count: int | None = None
    detail: str = ""


@dataclass(frozen=True)
class RedFirstResult:
    applicable: bool
    red: bool
    green: bool
    detail: str = ""
    reverted_outcome: str = ""
    cases: int = 0


@dataclass(frozen=True)
class MutantSpec:
    id: str
    path: str
    old: str
    new: str


@dataclass(frozen=True)
class MutantResult:
    spec: MutantSpec
    status: str  # killed | survived | error (unresolved after rerun) | trivial | invalid
    detail: str = ""
    line: int | None = None


@dataclass(frozen=True)
class LlmStatus:
    requested: bool
    api: str = ""
    model: str = ""
    error: str = ""  # bounded code only, never raw exception text
    skipped: str = ""  # why mutation testing was deliberately not run (not an LLM failure)
    detail: str = ""  # optional sanitized transport detail (e.g. HTTP 404 Not Found, TimeoutError)


@dataclass(frozen=True)
class RunUsage:
    """Per-run LLM token and latency totals; None means the provider did not report the count."""
    calls: int = 0
    prompt_tokens: int | None = 0
    completion_tokens: int | None = 0
    total_tokens: int | None = 0
    elapsed_ms: int | None = 0
    api: str = ""
    model: str = ""


@dataclass(frozen=True)
class Evidence:
    identity: IdentityResult
    scope: ScopeResult = ScopeResult(False)
    gate: GateResult | None = None
    red: RedFirstResult | None = None
    mutants: tuple[MutantResult, ...] = ()
    llm: LlmStatus = LlmStatus(False)
    allow_deterministic_only: bool = False
    error: str = ""  # preflight / infrastructure failure
    hygiene: tuple[str, ...] = ()
    usage: RunUsage | None = None
    test_only: bool = False
    non_test_files: tuple[str, ...] = ()
    runner_mismatch: str = ""


@dataclass(frozen=True)
class Report:
    label: str
    reasons: tuple[str, ...]
    evidence: Evidence
    notes: tuple[str, ...] = field(default=())
