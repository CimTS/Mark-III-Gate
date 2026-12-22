---
name: mark-skeptic
description: Independently verify a code change with Mark III (mark-skeptic) before handing work back, opening a PR, or claiming a bug fix or feature is done. Use whenever you finish editing code and tests in a git repository (Python, Node.js, Java/JUnit, JUnit XML or TAP output from any language, or any language with a test command).
---

# Verify your work with Mark III

Before you say a fix or feature is done, verify the commit with `mark-skeptic`. It clones
the repo into a scratch directory, checks file scope, proves the test fails without the fix
and passes with it (red-first), runs the full-suite gate, and (when an LLM is configured)
mutates the changed production code to see whether your tests catch regressions.

## Install (once)

```bash
uvx --from git+https://github.com/CimTS/Mark-III-Gate mark-skeptic --help
# or: pip install git+https://github.com/CimTS/Mark-III-Gate
```

## Run

Commit your change on a branch first, then run from the repo root:

```bash
# With a local Ollama or OpenAI-compatible model for mutation testing (strongest):
mark-skeptic --base <base-ref> --head HEAD \
  --allowed-globs '<files-you-were-asked-to-change>' \
  --llm-url http://localhost:11434 --llm-model qwen2.5-coder:14b

# Deterministic CI mode (no LLM — still checks scope, red-first and full-suite gate):
mark-skeptic --base <base-ref> --head HEAD \
  --allowed-globs '<files-you-were-asked-to-change>' \
  --no-llm --allow-deterministic-only
```

`--runner {auto,pytest,node,java,godot,unity,unreal,ctest,junit,tap,generic}` (default `auto`)
picks `unreal` when `--engine-dir` is set. Otherwise, when `--test-cmd` is given, it classifies
that command first: `pytest` when it invokes pytest, `node` when it starts with `node`,
`java` when it invokes `gradle`/`./gradlew`/`mvn`/`./mvnw`, `godot` or `unity` when it invokes
those runners, `ctest` when it invokes `ctest`, `unity` when any other command is combined with
`--nunit-xml`, `junit` when any other command is combined with `--junit-dir`, and `generic`
for anything else. Without `--test-cmd`, it falls back to changed test files (Python, Node,
Java, Godot, Unity) and project markers, then `pytest`. `tap` is never picked automatically.
Pass `--runner` explicitly in mixed repositories, because changed Python or Node tests win
when no `--test-cmd` is given.

```bash
# Node.js: targeted tests default to the changed node test files; default gate is node --test
mark-skeptic --base <base-ref> --head HEAD --allowed-globs 'src/*' 'tests/*' \
  --no-llm --allow-deterministic-only

# Java / JUnit (Gradle or Maven): validates fresh JUnit XML and native --baseline-count
mark-skeptic --base <base-ref> --head HEAD --runner java \
  --test-cmd './gradlew test --rerun-tasks' --allowed-globs 'src/*' \
  --no-llm --allow-deterministic-only

# JUnit XML from any build: --test-cmd plus --junit-dir (or MARK_SKEPTIC_JUNIT_DIR)
mark-skeptic --base <base-ref> --head HEAD --runner junit --test-cmd '<test command>' \
  --junit-dir <junit-xml-dir> --no-llm --allow-deterministic-only

# TAP v13/v14 output: --runner tap is never picked automatically
mark-skeptic --base <base-ref> --head HEAD --runner tap --test-cmd '<TAP-printing command>' \
  --no-llm --allow-deterministic-only

# Compiled or assembled code: --build-cmd runs first; a failed build is never red or a kill
mark-skeptic --base <base-ref> --head HEAD --runner generic \
  --build-cmd '<build command>' --test-cmd '<compiled test binary>' \
  --allowed-globs 'src/*' 'tests/*' --no-llm --allow-deterministic-only

# Any other language or runner: --test-cmd is required (generic judges only the exit status)
mark-skeptic --base <base-ref> --head HEAD --test-cmd 'cargo test' \
  --allowed-globs 'src/*' 'tests/*' --no-llm --allow-deterministic-only
```

Optional flags: `--build-timeout S` (default: `--test-timeout`), `--engine-dir DIR`
(required for `--runner unreal`, mounted read-only at `/opt/ue` inside `bwrap`),
`--nunit-xml PATH` (for `--runner unity`), `--test-globs GLOB ...` (replaces the test-file
heuristics, so a file counts as a test only if it matches) and `--mutant-workers N` (1..16,
default 4). Test files are recognised across languages by path
(`tests/`, `*_test.go`, `AddTest.cpp`, `MyApp.Tests/`, `test_*.gd`, ...). Tests written inside
a production file, such as Rust `#[cfg(test)]` in `src/lib.rs`, count as production code, so
keep them in separate test files for red-first.

With an LLM, `--max-mutants N` (default 12) is a ceiling: the number of mutants requested is
scaled down to the added non-blank, non-comment production lines in the diff (at least 2,
never above the ceiling). Mutants that only change comments or whitespace are reported as
`trivial` and not run. Ollama requests are sent with `"think": false`;
OpenAI-compatible requests never send `think`. See the README for details.

`--runner generic` without `--test-cmd` fails closed (`WEAK`). For generic runs, any clean
non-zero exit on the reverted base counts as red, because the exit status does not show why
the command failed. `--runner java` requires fresh JUnit XML reports and verified assertion
failures (compile/setup/discovery errors and non-compiling mutants never count as red or
kills). `--runner junit` and `--runner tap` likewise fail closed on missing, stale or
malformed reports. `--baseline-count` uses validated JUnit XML counts for `java`/`junit`,
executed passing TAP points for `tap`, and a pytest-style `N passed` summary otherwise
(a `node` gate command uses its TAP pass count). See the README for details.

Reports go to `.mark-skeptic/` by default; do not commit them.

## Reading the result

| Exit | Verdict | What you do |
|---|---|---|
| 0 | REAL | Done. Quote the report path and sha256 in your hand-back. |
| 1 | WEAK | Not done. Read the Findings: make the test fail without the fix (no tautologies, no import, compile or fixture errors standing in for a failure), fix the gate, or strengthen tests until surviving mutants die. Re-run. |
| 2 | SUSPICIOUS | Stop. Revert edits outside the declared scope or explain them to the user. Do not widen the scope just to pass. |
| 3 | ERROR | Infrastructure or usage problem (disk full, competing test run, bad base, patch does not apply). Fix the input and re-run; it says nothing about your change. |

Token usage: every report has a `Token usage:` line (calls, prompt/completion/total tokens,
elapsed ms, model, api). `--token-log <path>` or `MARK_SKEPTIC_TOKEN_LOG` appends one JSON line
per run; `mark-skeptic stats --token-log <path> [--json] [--last N]` summarizes the ledger
read-only. A `; cause:` suffix on a red-first finding names the exception and, when known, the
failing test as `(at ...)`.

## Rules

- Never edit tests, scope or flags only to turn a verdict green. Fix the code or the test's evidence.
- Never claim a change is verified unless Mark III returned REAL (exit 0) for the exact commit you hand back.
- Report WEAK and SUSPICIOUS findings honestly, verbatim.
