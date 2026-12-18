# Mark III (`mark-skeptic`)

Mark III independently verifies a patch before you merge it or open a PR. It never trusts
the author's claim that "tests pass". It checks the claim itself, in a scratch clone, and
writes a deterministic verdict. It works on Python (`pytest`), Node.js (`node --test`) and,
through any test command, other languages and test runners such as Rust (`cargo test`),
Go (`go test`), C# (`dotnet test`) or shell tests.

| Verdict | Exit | Meaning |
|---|---|---|
| `REAL` | 0 | The tests prove the change: red without the fix, green with it, gate green, mutants killed |
| `WEAK` | 1 | The change may work, but the evidence does not prove it (tautological test, surviving mutant, failing gate, ...) |
| `SUSPICIOUS` | 2 | Out-of-scope edits, identity mismatch, or required review missing |
| `ERROR` | 3 | Preflight or infrastructure failure (scratch disk full, competing test run timed out, bad repo/base, unusable patch, usage error) |

## What it checks

1. **Scratch identity.** `git clone --no-hardlinks` of your repo into a private temp dir, origin
   removed, checked out at `--base`. The candidate is either the `--base..--head` diff (and the
   applied tree must equal the head tree byte for byte) or a `--patch` file. Your repo is only read.
2. **Strict scope.** With `--allowed-files` / `--allowed-globs`, any change outside the declared
   scope is `SUSPICIOUS`. The gate stops before running candidate tests or sending the diff to an LLM.
3. **Red-first.** Every changed production file is reverted to base and the targeted
   tests run under the observer of the selected runner (see [Test runners](#test-runners)). They must
   fail behaviorally. For `pytest`, that means a verified `assert` in the test body
   (checked against the test module's AST) or an exception raised from a changed production file.
   Setup, fixture, import, collection or deselection errors never count as red. With the fix restored,
   the exact same collected cases must pass.
4. **Full-suite gate.** `--gate-cmd` on the patched tree, with an optional `--baseline-count`
   floor so silently dropped tests cannot pass. The default gate follows the runner:
   `<python> -m pytest -q -p no:cacheprovider` for `pytest`, `node --test` for `node`, and the
   `--test-cmd` itself for `generic`.
5. **Bounded mutation testing (optional).** An LLM proposes up to 12 single-edit mutants. Each is
   validated (changed production file only, exact unique match, actual edits on patch-touched
   lines, whole-line insertions adjacent to them, still syntactically valid where checkable,
   not whitespace-only), applied in an isolated copy, and run against the
   targeted tests. Any surviving mutant makes the verdict `WEAK`.
6. **Deterministic report.** Markdown with no timestamps, paths or raw logs, plus a
   `.sha256` sidecar. Same evidence, same bytes.

Preflight fails fast (exit 3) when the scratch filesystem is at least 80% full, and waits up to
`--preflight-wait` seconds (default 180, polling every 5) for competing `pytest`/`tox`/`nox` runs.

## Quickstart

```bash
# run without installing (uv)
uvx --from git+https://github.com/CimTS/Mark-III-Gate mark-skeptic --help

# or install
pip install git+https://github.com/CimTS/Mark-III-Gate   # or: pip install -e .

# verify your branch against main, deterministic CI mode (no LLM)
mark-skeptic --base origin/main --head HEAD \
  --allowed-globs 'src/*' 'tests/*' \
  --no-llm --allow-deterministic-only

# verify a patch file with an explicit targeted test and gate
mark-skeptic --base main --patch fix.patch \
  --test-cmd 'python3 -m pytest -q tests/test_parser.py' \
  --gate-cmd 'python3 -m pytest -q' --baseline-count 412 \
  --no-llm --allow-deterministic-only
```

Python tests run with the interpreter from `--python` (default `python3` on `PATH`), so run Mark III
from an environment where your project and pytest are importable.

## Test runners

`--runner {auto,pytest,node,generic}` (default `auto`) chooses how the targeted tests are run
and judged for red-first and mutants, and which default gate is used. The full-suite gate
itself (`--gate-cmd`, or the default gate of the runner) is always judged by its exit status.

| Runner | For | Targeted tests judged by |
|---|---|---|
| `pytest` | Python projects | pytest observer: verified assertions, per-case records |
| `node` | JavaScript / ESM / CommonJS with `node --test` | strict TAP v13 parser |
| `generic` | any other language or test runner, via `--test-cmd` | exit status of `--test-cmd` |

### `auto` selection

With `--runner auto`, in this order:

1. `pytest` if `--test-cmd` is a pytest command (`python -m pytest ...`, `pytest ...`), or if the
   patch changes Python test files (`tests/` or `test/` directories, `test_*.py`, `*_test.py`,
   `conftest.py`).
2. `node` if `--test-cmd` starts with `node` or `nodejs`, or if the patch changes
   `.test.mjs` / `.test.js` / `.test.cjs` files (including under `__tests__/`).
3. `generic` if any other `--test-cmd` is given.
4. Otherwise `pytest`.

Because changed Python tests win over a non-pytest `--test-cmd`, pass `--runner node` or
`--runner generic` explicitly for mixed repositories. An explicit `--runner` is always used
as given.

### pytest

The targeted test command defaults to the Python test files the patch changed
(`<python> -m pytest -q -p no:cacheprovider <changed test files>`). An explicit `--test-cmd`
must be a pytest command; with the `pytest` runner, other commands get no red-first credit.

### Node.js (`node --test`)

Without `--test-cmd`, the targeted command is
`node --test --test-reporter=tap <changed .test.mjs/.test.js/.test.cjs files>`. An explicit
`--test-cmd` must start with `node` or `nodejs`; `--test` is added if missing and
`--test-reporter=tap` is injected unless a reporter was given.

The TAP v13 output is parsed strictly. The stream must start with `TAP version 13`, have
well-formed, consecutively numbered test points and plans, include the `# tests`, `# pass`,
`# fail`, `# cancelled`, `# skipped` and `# todo` summary lines, have summary counters that
agree with the test points, and have an exit status (0 or 1) that agrees with the failures.
Anything else is an error, never red and never a mutant kill. Skipped and TODO tests never
count as passes, and a run with only skips/todos gets no credit.

- **Red-first:** a failing test counts as red only when Node reports an assertion failure
  (`AssertionError` or `ERR_ASSERTION`). A file that failed to load or compile, or a
  `SyntaxError`, missing module or `ReferenceError`, is not red.
- **Mutants:** against a passing unmodified control with the same test cases, an assertion
  failure or another completed test-code failure (for example a `TypeError` thrown by the
  mutated code) kills the mutant. Load, syntax, module and reference errors are errors, not kills.

### Generic (`--test-cmd`)

`--test-cmd` runs through bash in the scratch tree. `--runner generic` needs `--test-cmd`;
without it the run fails closed (`WEAK`, "generic runner needs --test-cmd").

| Exit status | Meaning |
|---|---|
| `0` | pass |
| `1`..`125`, except `124` | completed test failure |
| `124` (timeout), `126` (not executable), `127` (not found), other codes, signals, timeouts | error: never red, never a mutant kill |

- **Red-first:** the reverted run must be a completed test failure and the patched run must pass.
  A reverted run that passes is tautological (`WEAK`).
- **Mutants:** a completed test failure against a passing unmodified control kills the mutant;
  exit `0` means it survived.

### Examples

```bash
# Python (auto picks pytest)
mark-skeptic --base origin/main --head HEAD --allowed-globs 'src/*' 'tests/*' \
  --no-llm --allow-deterministic-only

# Node.js ESM (auto picks node because tests/sum.test.mjs changed)
mark-skeptic --base origin/main --head HEAD --allowed-globs 'src/*' 'tests/*' \
  --gate-cmd 'node --test' --no-llm --allow-deterministic-only

# Node.js with an explicit test command and LLM mutation testing
mark-skeptic --base main --head HEAD --runner node \
  --test-cmd 'node --test tests/sum.test.mjs' \
  --llm-url http://localhost:11434 --llm-model qwen2.5-coder:14b

# Rust
mark-skeptic --base main --head HEAD --runner generic --test-cmd 'cargo test' \
  --allowed-globs 'src/*' 'tests/*' --no-llm --allow-deterministic-only

# Go, C#, or a shell test script (auto picks generic for a non-pytest, non-node --test-cmd)
mark-skeptic --base main --head HEAD --test-cmd 'go test ./...' --no-llm --allow-deterministic-only
mark-skeptic --base main --head HEAD --test-cmd 'dotnet test' --no-llm --allow-deterministic-only
mark-skeptic --base main --head HEAD --test-cmd 'sh tests/run.sh' --no-llm --allow-deterministic-only
```

## Multi-language mutation testing

- With the `pytest` runner, mutants target changed production files as before.
- With the `node` and `generic` runners, mutants may target any changed non-test file. Test
  files are recognised across languages: `tests/`, `test/` and `__tests__/` directories,
  `test_*` names, `*_test.py`, `conftest.py`, `*.test.*`, `*.spec.*` and `*_test.go`.
  Lockfiles (`package-lock.json`, `yarn.lock`, `pnpm-lock.yaml`, `Cargo.lock`, `go.sum`, ...)
  and binary files (containing a NUL byte) are never mutated, and the file must be UTF-8 text.
- Syntax checks: mutated `.py` files must still parse (`ast.parse`); mutated `.js`, `.mjs`
  and `.cjs` files are rejected when `node --check` reports a syntax error. Other languages
  have no syntax check; a mutant that does not build or load ends as an error, not a kill.
- In every language the same line-exact checks apply: the `old` text must occur exactly once,
  and a `SequenceMatcher` comparison of whole lines keeps every edit on lines the patch
  touched (whole-line insertions may border them).

**Stable proposals across retries.** The LLM only sees the diff of the changed production
files; test-file hunks are never included. Adding or editing tests on a retry while the
production change stays the same sends the same prompt bytes, so the mutant set does not
churn. LLM requests use `temperature: 0` and `seed: 0` (Ollama `options`, and
OpenAI-compatible payloads).

## LLM mutation testing

```bash
# Ollama (/api/chat)
mark-skeptic --base main --head HEAD --llm-url http://localhost:11434 --llm-model qwen2.5-coder:14b

# OpenAI-compatible (/v1/chat/completions: llama.cpp server, vLLM, LM Studio, hosted APIs)
export MARK_SKEPTIC_LLM_API_KEY=...   # only if the server needs a bearer token
mark-skeptic --base main --head HEAD --llm-url http://localhost:8080/v1 --llm-model local-model
```

`--llm-api auto` (default) treats a URL path containing `/v1` as OpenAI-compatible and anything
else as Ollama; force it with `--llm-api ollama|openai`. `MARK_SKEPTIC_LLM_URL`,
`MARK_SKEPTIC_LLM_MODEL` and `MARK_SKEPTIC_LLM_API` set defaults. The model only proposes
mutants; test results decide.

Without an LLM, a run is `SUSPICIOUS` unless you opt in to deterministic-only review with
`--no-llm --allow-deterministic-only`. An unreachable LLM is treated the same way.

## Limitations

- **Generic red-first relies on the exit status only.** It cannot tell an assertion failure
  from a compile or setup failure, so any completed failure (exit `1`..`125` except `124`)
  on the reverted base counts as red, as long as the patched run passes.
- **`--baseline-count` expects the `N passed` summary of pytest.** A Node or generic gate that
  prints no such summary fails closed with "gate passed but printed no 'N passed' summary".
- **TypeScript** files can be mutated, but running `.ts` tests under `node --test` needs
  extra setup (a Node version with TypeScript support or a loader).
- **Node case matching uses test names.** Passing TAP lines carry no file location, so tests
  with the same name in different files are told apart only by order of appearance.
- **Lockfiles and binaries in the mutant prompt.** On `node` and `generic` runs they are not
  classified as tests, so they can still appear in the production diff sent to the LLM,
  although mutants of them are rejected.
- **OpenAI `seed`.** OpenAI-compatible payloads include `"seed": 0`. A strict third-party
  server that rejects unknown fields may fail the LLM request.
- A test-only or docs-only change has no production file to revert, so red-first is not
  applicable and the verdict cannot be `REAL`.

## GitHub Actions

```yaml
name: mark-skeptic
on: pull_request
jobs:
  verify:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - run: pip install -e . pytest git+https://github.com/CimTS/Mark-III-Gate
      - run: |
          mark-skeptic --base "origin/${{ github.base_ref }}" --head HEAD \
            --allowed-globs 'src/*' 'tests/*' \
            --no-llm --allow-deterministic-only \
            --out-dir mark-report
      - if: always()
        uses: actions/upload-artifact@v4
        with:
          name: mark-verdict
          path: mark-report/
```

For Node.js or other languages, add the matching `setup-node` (or other toolchain) step and
pass `--runner` / `--test-cmd` / `--gate-cmd` as needed.

## Agent skill

`skills/mark-skeptic/SKILL.md` teaches coding agents (Claude Code, OpenCode, Antigravity and
other `SKILL.md`-aware tools) to run Mark III before declaring work done:

```bash
npx skills add CimTS/Mark-III-Gate
```

## Development

```bash
python3 -m pytest -q
```

The suite builds throwaway git repos and a local fake LLM server; it needs no network.
The Node.js tests run real `node --test` and are skipped when `node` is not installed.

## License

Apache-2.0. See `LICENSE`.
