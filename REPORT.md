# Mark III (`mark-skeptic`) build report

For: Neon's independent review. Local repository only, branch `main`, nothing pushed, no remote configured.

## What was built

A standalone extraction of Mark's patch-verification engine as an installable Python package
(`mark-skeptic`, branded **Mark III**) plus an agent skill. Python 3.11+, stdlib only at runtime
plus `pytest` (declared dependency, used for test observation). Apache-2.0.

## Layout

```
pyproject.toml            setuptools>=77, console script mark-skeptic = mark_skeptic.cli:main
LICENSE                   Apache-2.0 (canonical text)
README.md                 quickstart (uvx / pip), GitHub Actions, LLM flags, deterministic CI mode
skills/mark-skeptic/SKILL.md   agent skill (frontmatter: name, description)
src/mark_skeptic/
  cli.py            argparse CLI; exit 0 REAL, 1 WEAK, 2 SUSPICIOUS, 3 ERROR (usage errors also 3)
  preflight.py      scratch-disk fail-fast + bounded competing-run wait (injectable sleep/clock)
  sandbox.py        git clone --no-hardlinks at base, origin removed; base..head diff or patch file
  scope.py          --allowed-files / --allowed-globs, test-path rules
  pytest_observer.py  child-process pytest plugin (AST-verified assertions, production-frame hashes)
  evidence.py       strict case-record classifier (setup/call/teardown, rc agreement, no problems)
  red_first.py      revert production files -> must fail verifiably; restore -> same cases pass
  gate.py           full-suite gate, optional --baseline-count floor
  mutants.py        validation + isolated execution of LLM-proposed mutants, serial rerun of survivors
  llm.py            Ollama /api/chat and OpenAI-compatible /v1/chat/completions client
  verdict.py        hard veto engine (SUSPICIOUS > WEAK > REAL; ERROR for no evidence)
  report.py         deterministic markdown report + .sha256 sidecar
  models.py, proc.py
tests/              97 tests (see below)
```

## Verification discipline kept from the original

- Scratch clone with `--no-hardlinks`, origin removed, hooks disabled, the source repo only read.
- Red-first: a revert must fail with an `assert` located by AST in the test body, a `pytest.raises`
  "DID NOT RAISE" on its `with` line, or an exception whose frame is a changed production file.
  Setup, fixture, import, collection, deselection, skip and unsupported-runner failures never count.
  The restored tree must pass the exact same collected cases.
- Mutants: only changed production files, exact unique `old` match, rerun of survivors/errors,
  kill credited only against a clean unmodified control with the same case set.

## Deliberate changes and additions

- Generic gate (`--gate-cmd`, default `python3 -m pytest -q -p no:cacheprovider`) with an optional
  `--baseline-count` floor parsed from the "N passed" summary; gate output is kept out of the report.
- Range mode binds identity: the applied scratch tree must equal `head^{tree}` byte for byte (else SUSPICIOUS).
- Mutant validation is stricter: the snippet must overlap a line the patch added or changed, the
  mutated Python file must still parse, duplicates are rejected; a production exception from the
  mutated file counts as a kill.
- With an LLM requested but no admissible mutant run, the verdict is WEAK (unless deterministic-only).
- No LLM and no `--allow-deterministic-only` is SUSPICIOUS, mirroring "deep review without audit".
- Bad repo/base, unappliable patch, full scratch disk and competing-run timeout are exit 3 (ERROR).
- Observer fix: under pytest 9, the last traceback frame of a "DID NOT RAISE" failure is pytest's own
  `raises.py`, so reading `traceback[-1]` never credited it. Mark III drops trailing frames that live
  inside pytest's package for that case only, then applies the same AST check.
- Reports carry no timestamps, paths, hostnames or raw logs, so the same evidence gives the same sha256.
- Not carried over: intent/fidelity audit, visual evidence, risk tiers, the LLM hollow-test audit,
  project-specific gate wiring and event logs.

## Results

- `python3 -m pytest -q`: **97 passed** (about 18 s, no network; fake LLM on 127.0.0.1).
- `ruff check src tests`: clean. `git diff --check`: clean. `git status`: clean.
- Controls covered: REAL bugfix via Ollama and via OpenAI-compatible fake servers (mutant killed),
  production-exception red, `pytest.raises` red, patch-file (mbox and plain diff) modes, deterministic
  report and sidecar; tautological test WEAK; import-error and fixture-error on base not REAL (WEAK);
  explicit `raise AssertionError` / bare raise not red; out-of-scope edit SUSPICIOUS; surviving mutant
  WEAK; only-invalid mutants WEAK; failing gate WEAK; baseline drop WEAK; failing unrelated suite test
  WEAK; no-LLM without opt-in SUSPICIOUS; unreachable LLM SUSPICIOUS (REAL with opt-in); test-only
  patch WEAK; unsupported runner no credit; tree mismatch SUSPICIOUS; bad base, non-repo, unappliable
  patch and usage error all exit 3; scratch full exits 3 without probing or sleeping; bounded wait
  clears on retry and blocks after 180 s with a fake clock (36 polls, zero real sleeping); source repo
  unchanged after a full run.
- Self-mutation check of this package: 20 hand-written mutants across observer, evidence, scope,
  red-first, mutants, preflight, sandbox, verdict, gate and llm; **20/20 killed** by the suite.
- Hygiene scan (`tests/test_repo_hygiene.py`): forbidden hostnames, personal paths, usernames and
  origin-project names are assembled from fragments and checked against every tracked and untracked
  file, this report included; a planted-token control proves the scanner fires. Result: 0 hits.

## Isolated install and end-to-end

Run in a throwaway `/tmp/mark-skeptic-e2e-*` directory (venv removed afterwards, `e2e.log` kept):

- `python3 -m venv` + `pip install -e <repo>`: OK; `mark-skeptic --version` prints `mark-skeptic 3.0.0 (Mark III)`.
- Real bugfix repo, `--no-llm --allow-deterministic-only`, scope declared: **REAL, exit 0**, sidecar verifies.
- Tautological fix repo, same flags: **WEAK, exit 1** ("still pass with the fix reverted").
- Real bugfix with a local fake LLM (one killing mutant, one equivalent mutant) via `/api/chat` and
  `/v1/chat/completions`: **WEAK, exit 1** (equivalent mutant survives), identical report digest on both APIs.
- Temp source repos unchanged after the runs.
- `uvx --from <repo> mark-skeptic --version`: OK.

## Caveats

- Target repo is CimTS/Mark-III-Gate; README git URLs and `npx skills add` now use CimTS/Mark-III-Gate instead of `<owner>` placeholders.
- Targeted tests must be pytest. Tests run with `--python` (default `python3` on PATH), which must be 3.11+.
- Equivalent mutants proposed by the LLM survive and make the verdict WEAK by design.
- Scope globs use fnmatch, so `*` also matches `/`.
- POSIX only (bash/sh gate, `/proc` or `pgrep` process scan); Windows untested.
