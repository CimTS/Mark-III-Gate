"""mark-skeptic: the Mark III command line.

Exit codes: 0 REAL, 1 WEAK, 2 SUSPICIOUS, 3 preflight / infrastructure / usage error.
"""
from __future__ import annotations

import argparse
import os
import shlex
import sys
from pathlib import Path

from mark_skeptic import DISPLAY_NAME, __version__, gate, llm, mutants, preflight, red_first, sandbox, scope
from mark_skeptic.evidence import DEFAULT_PYTHON
from mark_skeptic.models import EXIT_CODES, Evidence, GateResult, IdentityResult, LlmStatus, RedFirstResult, Report
from mark_skeptic.proc import git
from mark_skeptic.report import report_name, write_report
from mark_skeptic.verdict import decide

EPILOG = """exit codes: 0 REAL, 1 WEAK, 2 SUSPICIOUS, 3 preflight/infrastructure/usage error

examples:
  mark-skeptic --base origin/main --head HEAD --allowed-globs 'src/*' 'tests/*' \\
      --llm-url http://localhost:11434 --llm-model qwen2.5-coder:14b
  mark-skeptic --base origin/main --patch fix.patch --no-llm --allow-deterministic-only
"""


class _Parser(argparse.ArgumentParser):
    def error(self, message):  # usage errors are exit 3, never confused with SUSPICIOUS (2)
        self.print_usage(sys.stderr)
        self.exit(3, f"{self.prog}: error: {message}\n")


def build_parser() -> argparse.ArgumentParser:
    env = os.environ.get
    p = _Parser(prog="mark-skeptic",
                description=f"{DISPLAY_NAME}: independently verify a patch before you merge it. "
                            "Scratch clone at base, strict file scope, AST-verified red-first, "
                            "full-suite gate, optional LLM mutation testing, deterministic verdict.",
                epilog=EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version=f"mark-skeptic {__version__} ({DISPLAY_NAME})")
    c = p.add_argument_group("candidate")
    c.add_argument("--repo", default=".", help="local git repository to verify (read only; default: .)")
    c.add_argument("--base", required=True, help="base commit/ref the candidate applies to")
    src = c.add_mutually_exclusive_group()
    src.add_argument("--head", help="candidate commit/ref; verifies the base..head diff (default: HEAD)")
    src.add_argument("--patch", help="candidate patch file (git format-patch mbox or plain git diff)")
    s = p.add_argument_group("scope")
    s.add_argument("--allowed-files", nargs="+", action="extend", default=[], metavar="PATH",
                   help="files the candidate may change (exact repo-relative paths)")
    s.add_argument("--allowed-globs", nargs="+", action="extend", default=[], metavar="GLOB",
                   help="fnmatch globs the candidate may change ('*' also matches '/')")
    t = p.add_argument_group("tests")
    t.add_argument("--python", default=env("MARK_SKEPTIC_PYTHON", DEFAULT_PYTHON),
                   help="interpreter for default test and gate commands (default: python3)")
    t.add_argument("--test-cmd", help="targeted pytest command for red-first and mutants "
                   "(default: '<python> -m pytest -q -p no:cacheprovider <test files changed by the patch>')")
    t.add_argument("--test-timeout", type=float, default=red_first.TEST_TIMEOUT, metavar="S")
    t.add_argument("--gate-cmd", help="full-suite gate command run with bash in the scratch tree "
                   "(default: '<python> -m pytest -q -p no:cacheprovider')")
    t.add_argument("--no-gate", action="store_true", help="skip the full-suite gate (noted in the report)")
    t.add_argument("--baseline-count", type=int, metavar="N",
                   help="minimum 'N passed' the gate must report; fewer counts as dropped tests")
    t.add_argument("--gate-timeout", type=float, default=gate.GATE_TIMEOUT, metavar="S")
    m = p.add_argument_group("mutation testing")
    m.add_argument("--llm-url", default=env("MARK_SKEPTIC_LLM_URL"),
                   help="Ollama base URL (http://host:11434) or OpenAI-compatible base (http://host:8080/v1)")
    m.add_argument("--llm-model", default=env("MARK_SKEPTIC_LLM_MODEL"), help="model name")
    m.add_argument("--llm-api", choices=llm.APIS, default=env("MARK_SKEPTIC_LLM_API", "auto"),
                   help="auto: '/v1' in the URL path means OpenAI-compatible, otherwise Ollama")
    m.add_argument("--llm-timeout", type=float, default=llm.LLM_TIMEOUT, metavar="S")
    m.add_argument("--max-mutants", type=int, default=mutants.MAX_MUTANTS, metavar="N")
    m.add_argument("--no-llm", action="store_true", help="skip LLM mutation testing")
    m.add_argument("--allow-deterministic-only", action="store_true",
                   help="accept REAL without LLM mutation evidence (pure CI mode)")
    o = p.add_argument_group("output and preflight")
    o.add_argument("--out", help="report file path (default: <out-dir>/mark-verdict-<head8>.md)")
    o.add_argument("--out-dir", default=".mark-skeptic", help="report directory (default: .mark-skeptic)")
    o.add_argument("--tmp-root", help="scratch parent directory (default: system temp dir)")
    o.add_argument("--max-tmp-used", type=float, default=preflight.MAX_TMP_USED, metavar="FRACTION",
                   help="fail fast (exit 3) when the scratch filesystem is at least this full (default: 0.80)")
    o.add_argument("--preflight-wait", type=float, default=preflight.DEFAULT_WAIT_S, metavar="S",
                   help="max seconds to wait for competing test runs to finish (default: 180)")
    o.add_argument("--preflight-poll", type=float, default=preflight.DEFAULT_POLL_S, metavar="S")
    o.add_argument("--no-competing-check", action="store_true",
                   help="do not look for competing pytest/tox/nox processes")
    o.add_argument("--keep-scratch", action="store_true", help="keep the scratch clone for debugging")
    return p


def default_test_cmd(work: Path, changed, python: str) -> str:
    tests = [p for p in changed if scope.is_test_path(p) and p.endswith(".py")
             and Path(p).name != "conftest.py" and (work / p).is_file()]
    if not tests:
        return ""
    return " ".join([shlex.quote(python), "-m", "pytest", "-q", "-p", "no:cacheprovider",
                     *map(shlex.quote, tests)])


def pipeline(args, root: Path) -> Evidence:
    head = None if args.patch else (args.head or "HEAD")
    work, ident = sandbox.prepare(args.repo, args.base, root, head=head, patch=args.patch)
    allow = args.allow_deterministic_only
    want_llm = not args.no_llm and bool(args.llm_url)
    llm_status = LlmStatus(want_llm, args.llm_api, args.llm_model or "")
    if not ident.ok:
        return Evidence(ident, llm=llm_status, allow_deterministic_only=allow)
    sc = scope.check(ident.changed, args.allowed_files, args.allowed_globs)
    if sc.stray:
        return Evidence(ident, sc, llm=llm_status, allow_deterministic_only=allow)
    test_cmd = args.test_cmd or default_test_cmd(work, ident.changed, args.python)
    if args.no_gate:
        gate_res = GateResult(False, detail="skipped")
    else:
        cmd = args.gate_cmd or f"{shlex.quote(args.python)} -m pytest -q -p no:cacheprovider"
        gate_res = gate.run_gate(work, cmd, timeout=args.gate_timeout, baseline_count=args.baseline_count)
        red_first.restore(work)
    if test_cmd:
        red = red_first.check(work, ident.base, ident.changed, test_cmd, args.test_timeout)
    else:
        red = RedFirstResult(False, False, False, "no test files in the patch and no --test-cmd")
    found = ()
    gate_ok = args.no_gate or gate_res.passed
    candidate_ok = gate_ok and red.applicable and red.green
    if want_llm and not candidate_ok:
        # The candidate already fails its gate or its patched tests: mutants would only run
        # against a failing control. Skip the LLM call; the verdict stays driven by that failure.
        llm_status = LlmStatus(True, args.llm_api, args.llm_model or "", skipped="candidate checks failed")
    elif want_llm:
        diff = git(work, "diff", "--no-renames", "--no-ext-diff", ident.base, "HEAD")
        try:
            if not diff.ok:
                raise llm.LlmError("cannot diff the candidate", "llm_config")
            if not test_cmd:
                raise llm.LlmError("no targeted tests to run mutants against", "llm_config")
            specs = llm.propose_mutants(diff.out, args.llm_url, args.llm_model or "", api=args.llm_api,
                                        timeout=args.llm_timeout)
            found = mutants.run_mutants(specs, ident.changed, work, root / "mutants", test_cmd, ident.base,
                                        max_mutants=args.max_mutants, timeout=args.test_timeout)
        except llm.LlmError as exc:
            llm_status = LlmStatus(True, args.llm_api, args.llm_model or "", exc.code)
    return Evidence(ident, sc, gate_res, red, found, llm_status, allow)


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.llm_url and not args.no_llm and not args.llm_model:
        print("mark-skeptic: --llm-model is required with --llm-url", file=sys.stderr)
        return 3
    tmp_root = args.tmp_root
    probe_path = tmp_root or os.environ.get("TMPDIR") or "/tmp"
    if tmp_root:
        Path(tmp_root).mkdir(parents=True, exist_ok=True)
    blocked = preflight.check(None, () if args.no_competing_check else None, path=probe_path,
                              max_used=args.max_tmp_used, wait_s=args.preflight_wait,
                              poll_s=args.preflight_poll)
    if blocked:
        ev = Evidence(IdentityResult(False, infra=True), error=f"preflight: {blocked}")
    else:
        root = sandbox.make_root(tmp_root)
        try:
            ev = pipeline(args, root)
        except (OSError, ValueError, RuntimeError) as exc:
            ev = Evidence(IdentityResult(False, infra=True), error=f"infrastructure: {type(exc).__name__}")
        finally:
            if args.keep_scratch:
                print(f"scratch kept: {root}", file=sys.stderr)
            else:
                sandbox.remove_root(root)
    label, reasons, notes = decide(ev)
    report = Report(label, reasons, ev, notes)
    out = Path(args.out) if args.out else Path(args.out_dir) / report_name(report)
    print(f"{DISPLAY_NAME} VERDICT: {label}")
    try:
        path, digest = write_report(report, out.expanduser())
        print(f"report: {path}\nsha256: {digest}")
    except OSError as exc:
        print(f"mark-skeptic: could not write report: {type(exc).__name__}", file=sys.stderr)
        label = "ERROR" if label == "REAL" else label
    for r in reasons:
        print(f"  - {r}")
    for n in notes:
        print(f"  note: {n}")
    return EXIT_CODES[label]
