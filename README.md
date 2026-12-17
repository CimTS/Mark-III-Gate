# Mark III (`mark-skeptic`)

Mark III independently verifies a patch before you merge it or open a PR. It never trusts
the author's claim that "tests pass". It checks the claim itself, in a scratch clone, and
writes a deterministic verdict.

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
3. **AST-verified red-first.** Every changed production file is reverted to base and the targeted
   tests run under a pytest observer. They must fail with a verified `assert` in the test body
   (checked against the test module's AST) or an exception raised from a changed production file.
   Setup, fixture, import, collection or deselection errors never count as red. With the fix restored,
   the exact same collected cases must pass.
4. **Full-suite gate.** `--gate-cmd` (default: `python3 -m pytest -q`) on the patched tree, with an
   optional `--baseline-count` floor so silently dropped tests cannot pass.
5. **Bounded mutation testing (optional).** An LLM proposes up to 12 single-edit mutants. Each is
   validated (changed production file only, exact unique match, actual edits on patch-touched
   lines, whole-line insertions adjacent to them, still valid Python, not whitespace-only),
   applied in an isolated copy, and run against the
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

The targeted test command defaults to the test files the patch changed. It must be a pytest
command (`python3 -m pytest ...` or `pytest ...`); other runners get no red-first credit.
Tests run with the interpreter from `--python` (default `python3` on `PATH`), so run Mark III
from an environment where your project and pytest are importable.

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

## License

Apache-2.0. See `LICENSE`.
