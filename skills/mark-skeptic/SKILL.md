---
name: mark-skeptic
description: Run Mark III (mark-skeptic) to independently verify a code change before declaring it done, committing it as finished, or opening a PR. Use after fixing a bug or adding behavior covered by pytest tests, when asked to prove a fix is real, or before handing work back to a reviewer.
---

# Mark III: verify before you say "done"

Mark III (`mark-skeptic`) re-checks your change in a scratch clone. It does not trust "tests pass".
It proves the tests fail without your production change (red-first), pass with it, keep the full
suite green, and (optionally) kill LLM-proposed mutants.

## When to run it

- You fixed a bug or added behavior and wrote or changed pytest tests for it.
- Before you report a task as complete, open a PR, or ask for review.
- Not for docs-only or test-only changes: with no production file there is nothing to prove red-first.

## How to run it

1. Commit your work on a branch (Mark III reads committed history; uncommitted edits are ignored).
   If you cannot commit, write a patch: `git diff <base> > /tmp/candidate.patch` (stage new files
   with `git add -N` first) and pass `--patch /tmp/candidate.patch`.
2. Declare the files you meant to change so scope creep is caught.
3. Run from an environment where the project and pytest import:

```bash
mark-skeptic --base <base-ref> --head HEAD \
  --allowed-files <path> [<path> ...]   # and/or --allowed-globs 'src/pkg/*' 'tests/*'
  --no-llm --allow-deterministic-only    # or: --llm-url <url> --llm-model <model>
```

Useful options: `--test-cmd 'python3 -m pytest -q tests/test_x.py'` (targeted tests; default is the
test files you changed), `--gate-cmd '<full suite>'`, `--baseline-count N`, `--out-dir <dir>`.
Reports go to `.mark-skeptic/` by default; do not commit them.

## Reading the result

| Exit | Verdict | What you do |
|---|---|---|
| 0 | REAL | Done. Quote the report path and sha256 in your hand-back. |
| 1 | WEAK | Not done. Read the Findings: make the test fail without the fix (no tautologies, no import or fixture errors standing in for a failure), fix the gate, or strengthen tests until surviving mutants die. Re-run. |
| 2 | SUSPICIOUS | Stop. Revert edits outside the declared scope or explain them to the user. Do not widen the scope just to pass. |
| 3 | ERROR | Infrastructure or usage problem (disk full, competing test run, bad base, patch does not apply). Fix the input and re-run; it says nothing about your change. |

## Rules

- Never edit tests, scope or flags only to turn a verdict green. Fix the code or the test's evidence.
- Never claim a change is verified unless Mark III returned REAL (exit 0) for the exact commit you hand back.
- Report WEAK and SUSPICIOUS findings honestly, verbatim.
