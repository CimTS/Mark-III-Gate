# Mark III (`mark-skeptic`)

Mark III independently verifies a patch before you merge it or open a PR. It never trusts
the author's claim that "tests pass". It checks the claim itself, in a scratch clone, and
writes a deterministic verdict. It works natively on Python (`pytest`), Node.js
(`node --test`), Java/JUnit (Gradle / Maven JUnit XML), Godot (`godot`), Unity (`unity`),
Unreal Engine (`unreal` with `--engine-dir`), and CTest (`ctest`), reads JUnit XML from any
build that writes it (`--runner junit`) and TAP v13/v14 output (`--runner tap`), and can use
any test command on other languages and test runners such as Rust (`cargo test`), Go
(`go test`), C# (`dotnet test`), C/C++ or shell tests. An optional `--build-cmd` compiles
first, so compile errors are never mistaken for test failures.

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
3. **Test hygiene.** [Source assertions](#source-assertions) against changed runtime code
   count as weak evidence even if they make a reverted fix fail or kill every mutant.
4. **Red-first.** Every changed production file is reverted to base and the targeted
   tests run under the observer of the selected runner (see [Test runners](#test-runners)). They must
   fail behaviorally. For `pytest`, that means a verified `assert` in the test body
   (checked against the test module's AST) or an exception raised from a changed production file.
   For `java`, that means a verified assertion `<failure>` in fresh JUnit XML produced by that
   invocation. Setup, compile, fixture, import, collection or deselection errors never count as red.
   With the fix restored, the exact same collected cases must pass.
   Between revisions the scratch tree is restored with `git reset --hard` and
   `git clean -fdxq`, which also removes ignored build artifacts (object files, `build/`,
   `target/`, ...), so stale binaries cannot leak from one run into the next.
5. **Full-suite gate.** `--gate-cmd` on the patched tree, with an optional `--baseline-count`
   floor so silently dropped tests cannot pass. The default gate follows the runner:
   `<python> -m pytest -q -p no:cacheprovider` for `pytest`, `node --test` for `node`,
   Gradle (`./gradlew test --rerun-tasks`) or Maven (`./mvnw test`) for `java`, and the
   `--test-cmd` itself for `generic`, `junit` and `tap`. For `java` and `junit`, the gate
   validates fresh JUnit XML and derives `--baseline-count` from executed passing test
   cases; for `tap`, from executed passing TAP points.
6. **Bounded mutation testing (optional).** An LLM proposes at most 12 single-edit mutants
   (`--max-mutants N`); for small diffs the cap is scaled down to the number of changed
   production lines (see **Mutant budget** under
   [Multi-language mutation testing](#multi-language-mutation-testing)). Each is
   validated (changed production file only, exact unique match, actual edits on patch-touched
   lines, whole-line insertions adjacent to them, still syntactically valid where checkable,
   not comment-only or whitespace-only), applied in an isolated copy, and run against the
   targeted tests. Any surviving or non-compiling/errored mutant makes the verdict `WEAK`.
7. **Deterministic report.** Markdown with no timestamps, paths or raw logs, plus a
   `.sha256` sidecar. Same evidence, same bytes.

Preflight fails fast (exit 3) when the scratch filesystem is at least 80% full, and waits up to
`--preflight-wait` seconds (default 180, polling every 5) for competing `pytest`/`tox`/`nox` runs.

### Source assertions

After identity and scope checks, Mark inspects added or modified test files in the scratch
tree before running the candidate. It uses the multi-language test names and directories
or your explicit `--test-globs`. A finding requires **both** a read of a changed runtime
file and an assertion on the raw text. It reports the assertion's test path and line as
`test hygiene: source-inspection assertion in tests/test_route.py:12`. This yields
`WEAK` so the author can replace the assertion with a behavioral check. A scope or
identity veto still takes precedence. Every surviving mutant still blocks `REAL`.

- Python AST analysis follows simple assignments, imports and aliases. It recognizes
  `inspect.getsource`, and reads via `open` or `Path.read_text` of a module's `__file__`,
  `inspect.getsourcefile` result or a repository path. Module names come from changed
  `.py` paths, with an optional `src/` prefix. Literal imports through `importlib` and
  explicit file locations also work. Triggers include literal `in` and `not in`, literal
  `re.search`, `re.match` or `re.fullmatch` in assertions, and the corresponding
  `unittest` membership and regex assertions.
- JavaScript and TypeScript checks cover `.js`, `.mjs`, `.cjs`, `.jsx`, `.ts`, `.mts`,
  `.cts` and `.tsx`. Lexical rules link `readFileSync` or `readFile` (including callback
  data) to direct string or regex checks such as `assert.ok(src.includes("token"))`,
  `assert.match(src, /token/)` and `expect(src).toContain("token")`. Paths can be literal,
  relative to the test, or built with `new URL` or `path.join` / `resolve` and `__dirname`.
- Only regular changed files of those runtime types qualify. Tests, symlinks,
  `fixtures/`, `__fixtures__/`, `setup.py`, `sw.js` and `service-worker.js` are excluded.
  Unchanged files, HTML, CSS, JSON, documentation and assertions on computed digests
  are outside this check. Literal path audits are exempt for test stems `static_audit`,
  `repo_hygiene`, `packaging`, `manifest`, `schema` and `service_worker` (strip `test_`,
  `_test`, `.test` or `.spec` and treat hyphens as underscores). Python module
  introspection still counts in those tests.

The check does not execute imports or infer arbitrary helper calls, dynamic paths or
cross-function data flow. If a mutant survives, check the reported production line.
When an adjacent guard already enforces the same outcome, remove the redundant branch
if behavior is preserved and rerun verification.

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

Requires Python `>=3.11`. Python tests run with the interpreter from `--python` (default
`python3` on `PATH`), so run Mark III from an environment where your project and pytest are
importable.

## Test runners

`--runner {auto,pytest,node,java,godot,unity,unreal,ctest,junit,tap,generic}` (default `auto`) chooses how the targeted
tests are run and judged for red-first and mutants, and which default gate is used. For `java`,
`junit` and `tap`, the full-suite gate uses the same structured observer as the targeted tests.
For `node`, a `node` gate command is judged by the Node observer. For other runners, the gate is
judged by its exit status (and pytest-style `N passed` summary when `--baseline-count` is set).

| Runner | For | Targeted tests judged by |
|---|---|---|
| `pytest` | Python projects | pytest observer: verified assertions, per-case records |
| `node` | JavaScript / ESM / CommonJS with `node --test` | strict TAP v13 parser |
| `java` | Java / JVM projects (Gradle, Maven, JUnit XML) | strict fresh JUnit XML observer |
| `godot` | Godot projects (GdUnit4 / GUT / JUnit XML) | strict Godot CLI / fresh JUnit XML observer |
| `unity` | Unity projects (NUnit3 XML via `--nunit-xml` / JUnit XML) | strict fresh NUnit3 / JUnit XML observer |
| `unreal` | Unreal Engine projects (confined in `bwrap` with `--engine-dir`) | strict UE Automation `index.json` observer |
| `ctest` | CMake / CTest C/C++ projects | strict CTest JUnit XML observer |
| `junit` | any build or language that writes JUnit XML, via `--test-cmd` | strict fresh JUnit XML observer |
| `tap` | any runner that prints TAP v13/v14, via `--test-cmd` | strict TAP v13/v14 parser |
| `generic` | any other language or test runner, via `--test-cmd` | exit status of `--test-cmd` (plus post-build signals, see below) |

### `auto` selection

With `--runner auto`, in this order:

1. `unreal` if `--engine-dir` is set.
2. `pytest` if `--test-cmd` is a pytest command (`python -m pytest ...`, `pytest ...`).
3. `node` if `--test-cmd` starts with `node` or `nodejs`.
4. `java` if `--test-cmd` starts with `gradle`/`./gradlew`/`mvn`/`./mvnw`.
5. `godot` or `unity` if `--test-cmd` invokes those runners.
6. `ctest` if `--test-cmd` invokes `ctest` or `ctest.exe` (a direct path, or `ctest` behind
   `env`/`bash`/`sh`/`zsh`).
7. `unity` if any other `--test-cmd` is given and `--nunit-xml` is set.
8. `junit` if any other `--test-cmd` is given **and** `--junit-dir` is given on the command line
   (`MARK_SKEPTIC_JUNIT_DIR` alone does not select `junit`).
9. `generic` if any other `--test-cmd` is given.
10. Without `--test-cmd`: `pytest` for changed Python test files (`tests/` or `test/` directories,
    `test_*.py`, `*_test.py`, `conftest.py`); `node` for changed `.test.mjs` / `.test.js` /
    `.test.cjs` files (including under `__tests__/`); `java` for changed Java test files
    (`src/test/java/...`, `src/it/java/...`, `*Test.java`, `*Tests.java`, `*IT.java`, `Test*.java`);
    `godot` for changed Godot test files; `unity` when `ProjectSettings/ProjectVersion.txt` exists
    and the patch changes Unity test files; `godot` when `project.godot` is present; `unity` when
    Unity project markers (`ProjectSettings/ProjectVersion.txt` and `Assets/`) are present; `java`
    when Gradle/Maven build files (`gradlew`, `build.gradle`, `build.gradle.kts`, `mvnw`, `pom.xml`)
    are present.
11. Otherwise `pytest`.

`tap` is never selected automatically; pass `--runner tap` explicitly. `auto` selects `unreal`
only from `--engine-dir`, and `ctest` only from a `ctest` `--test-cmd`. Pass `--runner`
explicitly in mixed-language repositories, because changed Python or Node tests win when no
`--test-cmd` is given. An explicit `--runner` is always used as given.

### pytest

The targeted test command defaults to the Python test files the patch changed
(`<python> -m pytest -q -p no:cacheprovider <changed test files>`). An explicit `--test-cmd`
must be a pytest command; with the `pytest` runner, other commands get no red-first credit.

Native pytest 9 subtests (`subtests` fixture and `unittest.TestCase.subTest`) are supported
without inflating parent counts:

- Each completed passing collected parent is counted once (parameterized cases remain distinct)
  for `--baseline-count`; subtest totals are reported separately.
- A verified assertion failure inside a subtest establishes red and kills relevant mutants even
  when later sibling subtests pass. Setup/teardown errors, skipped/xfailed subtests in red-first
  or mutation runs, unexplained extra non-subtest calls, and exit-status contradictions still
  fail closed as `incomplete`.
- Compatible with pytest 8 (without native subtests) and pytest 9 (with native subtests).

### Node.js (`node --test`)

Without `--test-cmd`, the targeted command is
`node --test --test-reporter=tap <changed .test.mjs/.test.js/.test.cjs files>`. An explicit
`--test-cmd` must start with `node` or `nodejs`; `--test` is added if missing and
`--test-reporter=tap` is injected unless a reporter was given.

The TAP v13 output is parsed strictly. The stream must start with `TAP version 13`, have
well-formed, consecutively numbered test points and plans, include the `# tests`, `# pass`,
`# fail`, `# cancelled`, `# skipped` and `# todo` summary lines, have summary counters that
agree with the test points, and have an exit status (0 or 1) that agrees with the failures.
Anything else is an error, never red and never a mutant kill. Each nested group has its
own plan. Case matching includes the parent group and the SKIP or TODO directive, so
skipping a previously failing test cannot establish a fix. A run with only skips/todos
gets no credit.

- **Red-first:** a failing test counts as red only when Node reports an assertion failure
  (`AssertionError` or `ERR_ASSERTION`). A file that failed to load or compile, or a
  `SyntaxError`, missing module or `ReferenceError`, is not red.
- **Mutants:** against a passing unmodified control with the same test cases, an assertion
  failure or another completed test-code failure (for example a `TypeError` thrown by the
  mutated code) kills the mutant. Load, syntax, module and reference errors are errors, not kills.

### Java / JUnit (Gradle & Maven)

Without `--test-cmd`, Mark III selects `./gradlew` (or `gradle`) when Gradle build markers
are present, or `./mvnw` (or `mvn`) when Maven markers are present, targeting changed Java
test classes (`--tests` for Gradle, `-Dtest=...` for Maven). Pass `--test-cmd` and
`--gate-cmd` explicitly for custom tasks, offline flags, or custom wrappers that emit JUnit XML
into standard Gradle (`build/test-results/**`) or Maven (`target/surefire-reports`,
`target/failsafe-reports`) report directories (or set `MARK_SKEPTIC_JUNIT_DIR` to a repo-relative
directory).

Before every invocation, Mark III cleans pre-existing JUnit XML reports in those directories and
records a filesystem mtime floor. After the process exits, only fresh, well-formed, internally
consistent JUnit XML files written during that invocation are accepted:

- **Red-first:** the reverted run must exit non-zero and produce fresh JUnit XML with at least one
  verified assertion `<failure>` (e.g. `AssertionFailedError`, `AssertionError`,
  `ComparisonFailure`, `MultipleFailuresError`), zero `<error>` entries, and the exact same
  positively identified `classname#name` test cases (including parameterized case names) as the
  passing patched run. Compilation failures, dependency resolution errors, discovery failures,
  lifecycle hook errors (`@BeforeAll`/`initializationError`), missing/stale/malformed XML,
  zero-test runs, and all-skipped runs are classified as incomplete (never red).
- **Mutants:** `src/test/java`, `src/it/java`, `*Test.java`, `*Tests.java`, `*IT.java`, and
  `Test*.java` stay out of mutation targets and prompts. Against a passing unmodified control
  with matching test identities, a verified assertion failure kills the mutant; a non-compiling
  mutant or build/infra failure is an error, never a kill.
- **Full-suite gate:** validates fresh JUnit XML and computes `--baseline-count` directly from
  the validated passing test count.

### JUnit XML (`--runner junit`)

For any build or language whose tests write JUnit XML (for example CTest, GoogleTest,
`dotnet test` with a JUnit logger, PHPUnit, or Jest/Vitest JUnit reporters). `--runner junit`
needs `--test-cmd`. The report directory comes from `--junit-dir DIR`, or from
`MARK_SKEPTIC_JUNIT_DIR` when `--junit-dir` is not given. It may be relative to the scratch
tree or absolute, but must resolve inside the scratch tree; a missing directory, a directory
outside the tree, or no directory at all makes the run incomplete (never red, never a kill).

As with `java`, pre-existing `.xml` files in the report directory are deleted before each
invocation (and again after `--build-cmd`), and only fresh, well-formed, internally consistent
JUnit XML written by that invocation is accepted:

- **Red-first:** the reverted run must exit non-zero and produce fresh JUnit XML with at least
  one `<failure>`, no `<error>` entries, and the same executed test cases as the passing
  patched run. Unlike `java`, `junit` does not check that a `<failure>` is an assertion type.
  `<error>` entries, missing, stale or malformed XML, zero executed tests and all-skipped runs
  are incomplete.
- **Mutants:** a run with `<failure>` entries against a passing unmodified control with the
  same test cases kills the mutant; incomplete runs are errors, never kills.
- **Full-suite gate:** validates fresh JUnit XML the same way; `--baseline-count` compares
  against the executed passing cases.
- **Subtests and count mismatches:** generic JUnit XML validation stays strict and never infers
  subtests from a `tests` vs `<testcase>` count difference alone. Without same-run observer
  corroboration, ambiguous XML fails closed as `incomplete` with the declared vs observed counts
  and guidance to use the native `pytest` runner (`--runner pytest` without `--junit-dir`).

### TAP (`--runner tap`)

For runners that print TAP v13 or v14 (for example `bats`, `prove`, C/C++ TAP harnesses or
Meson). `--runner tap` needs `--test-cmd` and is never picked by `auto`. The output is parsed
strictly: an optional `TAP version 13` or `TAP version 14` line (other versions are rejected),
exactly one top-level plan `1..N` with `N > 0`, either before or after the tests, top-level
points numbered consecutively from 1 and matching the plan, well-numbered nested subtests,
complete YAML diagnostic blocks, and no `Bail out!`.

- A passing run must exit 0 with no failing points. A failing run must exit non-zero (not a
  signal, timeout, 124, 126 or 127) and have at least one failing point; its failing points
  count as the behavioral failure. `SKIP` and `TODO` points never count, and a run with only
  skips/todos, malformed output or an exit status that disagrees with the points is
  incomplete.
- Test cases are identified by description (duplicates by order of appearance), and the
  reverted and patched runs, or the mutant and control runs, must execute the same cases.
- The full-suite gate parses TAP the same way; `--baseline-count` compares against the
  executed passing points.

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

#### Signals after a successful `--build-cmd`

When `--build-cmd` was given and succeeded, the generic runner also classifies these exit
statuses of `--test-cmd` (128 + signal, or death by that signal):

| Exit status | Signal | Outcome |
|---|---|---|
| `134` | `SIGABRT` (for example a failed C/C++ `assert()`) | completed test failure: counts as red-first and as a mutant kill |
| `132`, `135`, `136`, `139` | `SIGILL`, `SIGBUS`, `SIGFPE`, `SIGSEGV` | crash: kills a mutant, but never counts as red-first |

Without a successful `--build-cmd`, these statuses stay errors. Timeouts, `124`, `126`, `127`,
`137` (`SIGKILL`), `143` (`SIGTERM`) and other signals are always errors.

### Build step (`--build-cmd`)

`--build-cmd BUILD_CMD` runs an optional build (through bash, in the scratch tree) before every
targeted test run, every mutant and control run, and the gate. `--build-timeout S` limits it
(default: `--test-timeout`, 600 seconds). If the build fails or times out, the test command is
not run and the invocation is incomplete: a compile error on the reverted base is never red, a
non-compiling mutant is an error and never a kill, and a failed gate build fails the gate.
This keeps compile errors from compiled or assembled languages apart from test failures.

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

# Java / Gradle (explicit --runner java recommended in mixed-language repos)
mark-skeptic --base origin/main --head HEAD --runner java \
  --test-cmd './gradlew test --rerun-tasks --tests com.example.CalculatorTest' \
  --gate-cmd './gradlew test --rerun-tasks' --baseline-count 42 \
  --allowed-globs 'src/*' --no-llm --allow-deterministic-only

# Java / Maven
mark-skeptic --base origin/main --head HEAD --runner java \
  --test-cmd './mvnw -q test -Dtest=com.example.CalculatorTest' \
  --gate-cmd './mvnw -q test' --allowed-globs 'src/*' \
  --no-llm --allow-deterministic-only

# Rust
mark-skeptic --base main --head HEAD --runner generic --test-cmd 'cargo test' \
  --allowed-globs 'src/*' 'tests/*' --no-llm --allow-deterministic-only

# C/C++: build first, then run the compiled test binary
mark-skeptic --base main --head HEAD --runner generic \
  --build-cmd 'cc -o test_bin src/add.c tests/test_add.c' --test-cmd './test_bin' \
  --allowed-globs 'src/*' 'tests/*' --no-llm --allow-deterministic-only

# JUnit XML from any build (report directory relative to the repo)
mark-skeptic --base main --head HEAD --runner junit --test-cmd 'ctest --test-dir build --output-junit build/junit/results.xml' \
  --junit-dir build/junit --no-llm --allow-deterministic-only

# TAP output (explicit --runner tap is required)
mark-skeptic --base main --head HEAD --runner tap --test-cmd 'bats tests' \
  --no-llm --allow-deterministic-only

# Go, C#, or a shell test script (auto picks generic for a non-pytest, non-node, non-java --test-cmd)
mark-skeptic --base main --head HEAD --test-cmd 'go test ./...' --no-llm --allow-deterministic-only
mark-skeptic --base main --head HEAD --test-cmd 'dotnet test' --no-llm --allow-deterministic-only
mark-skeptic --base main --head HEAD --test-cmd 'sh tests/run.sh' --no-llm --allow-deterministic-only
```

## Multi-language mutation testing

- With the `pytest` runner, mutants target changed production files as before.
- With every runner except `pytest` (`node`, `java`, `junit`, `tap` and `generic`), mutants may
  target any changed non-test file, and red-first reverts every changed non-test file.
  Test files are recognised across languages by path, independent of the file extension
  (Rust, Go, C/C++, C#, Godot/GDScript, Java, JavaScript/TypeScript, Assembly, ...):
  - directories named `tests`, `test`, `__tests__`, `testdata`, `spec`, `specs`, `unittests`,
    `unit_tests` or `e2e`, and directories ending in `.tests`, `.test`, `.unittests` or
    `.integrationtests` (for example `MyApp.Tests/`);
  - file names starting with `test_`, or containing `.test.`, `.spec.`, `.tests.` or `.cy.`;
  - stems ending in `_test`, `_tests`, `_spec` or `_specs` (for example `calc_test.go`,
    `add_test.c`), or in `Test`, `Tests`, `Spec` or `Specs` (for example `AddTest.cpp`);
  - stems ending in `IT` after a lowercase letter (for example `OrderIT.kt`), or starting
    with `Test` followed by an uppercase letter (for example `TestAdd.cpp`);
  - the Python and Java conventions (`src/test/java/`, `src/it/java/`, `conftest.py`, ...).
- **Inline tests.** Classification works per file. Unit tests written inside a production
  file, such as Rust `#[cfg(test)]` modules in `src/lib.rs`, are treated as production code:
  reverting the fix also reverts those tests. For file-level red-first verification, keep
  such tests in separate test files (for example under `tests/`).
- **`--test-globs GLOB [GLOB ...]`** replaces the heuristics: when given, a changed file is a
  test file exactly when its repo-relative path matches one of the globs (`fnmatch`, `*`
  also matches `/`). Use it for unusual layouts or custom harnesses.
- Lockfiles (`package-lock.json`, `yarn.lock`, `pnpm-lock.yaml`, `Cargo.lock`, `go.sum`,
  `gradle.lockfile`, `flake.lock`, ...) are never mutated and never sent in the mutant
  prompt, for every runner. Binary files (containing a NUL byte) are never mutated, and the
  file must be UTF-8 text.
- Mutants are applied byte for byte, so CRLF line endings in the mutated file are preserved.
- `--mutant-workers N` sets how many mutants run in parallel, from 1 to 16 (default 4).
  Values outside that range are a usage error (exit 3). Mutants that survive or error on the
  first pass are rerun serially before they count.
- Syntax checks: mutated `.py` files must still parse (`ast.parse`); mutated `.js`, `.mjs`
  and `.cjs` files are rejected when `node --check` reports a syntax error. For Java and other
  compiled languages, the build tool catches non-compiling mutants and Mark III classifies them as
  errors, never kills.
- In every language the same line-exact checks apply: the `old` text must occur exactly once,
  and a `SequenceMatcher` comparison of whole lines keeps every edit on lines the patch
  touched (whole-line insertions may border them).

**Stable proposals across retries.** The LLM only sees the diff of the changed production
files; test-file hunks are never included. Adding or editing tests on a retry while the
production change stays the same sends the same prompt bytes, so the mutant set does not
churn. LLM requests use `temperature: 0` and `seed: 0` (Ollama `options`, and
OpenAI-compatible payloads).

**Mutant budget.** `--max-mutants N` (default 12) is the ceiling, not a target. Before asking
the model, Mark III counts the added, non-blank, non-comment production lines in the diff
(`count_changed_prod_lines`) and derives an effective cap (`effective_max_mutants`):
`max(1, min(ceiling, max(2, prod_lines)))`, where `ceiling` is `max(1, --max-mutants)`.
A diff with one changed production line therefore allows 2 mutants, a diff with 4 allows 4,
and larger diffs are capped at the ceiling. If no such production line is counted, the cap is
the ceiling. The same cap is written into the JSON schema (`maxItems`) and the prompt
("at most N; fewer is better — NEVER pad the list"), and proposals beyond it are dropped.

- Only `+` lines inside hunks of production files are counted. Test files and lockfiles are
  skipped, using the same `--runner` and `--test-globs` rules as mutant admissibility (with
  the `pytest` runner only Python test-file conventions apply). Deleted files (`+++ /dev/null`)
  and binary sections (`Binary files ... differ`, `GIT binary patch`) are skipped. The count
  uses the same diff excerpt as the prompt (the first 60,000 characters).
- Comment detection follows the file extension. In C-like languages (`//` and `/* ... */`),
  C `#include` / `#define` lines, Rust `#[...]` attributes and CSS `#id` selectors count as
  code, and block comments are tracked across lines; comment markers inside string literals
  on the same line are ignored. In other languages, a line whose first non-blank character
  is `#` is a comment.

The prompt also tells the model never to propose semantically equivalent or unkillable
mutants: comment-only, formatting or whitespace-only edits; equivalent path/string-joining or
formatting idioms; mutations to dead or unreachable fallback branches; and changes to default
initializers that are overwritten before first read.

**Trivial mutants.** A mutant whose `old` and `new` are identical, or that differs only in
comments or whitespace, is reported as `trivial` and never run, so it cannot survive or
count as a kill. The check (`is_trivial`) normalizes both snippets for the mutant's file
type: it removes `#` comments in Python, GDScript, shell, YAML, Ruby and similar languages,
`//` and `/* ... */` comments in C-like languages (Rust block comments may nest), and
`/* ... */` comments in CSS, and drops whitespace except where removing it would join two
words or two identical operator characters (`a b` vs `ab`, `+ +` vs `++`). String literals are kept
verbatim, including triple-quoted strings, Rust raw strings, C# verbatim strings and Go raw
strings. So edits inside strings (even `#` or `//` inside them), Python `//` floor division,
C/C# preprocessor lines, Rust attributes, CSS `#` selectors, shell `${#arr}` / `$#`,
commenting out code, and token-pasting edits are real mutants, not trivial ones.

**Mutant temp directories.** In the scratch `mutants/` directory, each mutant runs in its
own copy of the tree (`slot-<N>`), and its `TMPDIR` points to a sibling directory
(`slot-<N>-tmp`) outside that copy. The unmodified control run likewise uses
`unmodified` with `TMPDIR` set to `unmodified-tmp`. Because the temp
directory is not inside the project copy, a nested test runner started from a `tmp_path`
directory cannot pick up the project's `pyproject.toml` or other config as its rootdir.
The temp directories are removed after each run.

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

**Thinking models.** Ollama `/api/chat` requests are sent with `"think": false`, so
models that support thinking do not spend the response on a reasoning trace. OpenAI-compatible
`/v1/chat/completions` requests never include `think`.

Transient transport failures are retried once after a 1 second pause: HTTP 408, 429, 500,
502, 503 or 504, and connection-level errors (`URLError`, HTTP protocol errors, timeouts and
other `OSError`s). Other HTTP errors, such as 404, are not retried. If the request still
fails, the report and verdict show `llm_transport` with a short sanitized detail, such as
`HTTP 404 Not Found` or the exception type (for example `TimeoutError`). URLs, headers,
response bodies and credentials are never included.

Without an LLM, a run is `SUSPICIOUS` unless you opt in to deterministic-only review with
`--no-llm --allow-deterministic-only`. An unreachable LLM is treated the same way.

## Token usage and latency history

Every verdict report includes a compact `Token usage:` line in the evidence section, for
example:

```
Token usage: calls=1 prompt_tokens=1842 completion_tokens=96 total_tokens=1938 elapsed_ms=5210 model=qwen2.5-coder:14b api=ollama
```

`calls` counts every LLM HTTP attempt, including retries and failed attempts. Token counts come
from Ollama `prompt_eval_count` / `eval_count` and from the OpenAI-compatible `usage` object
(`prompt_tokens`, `completion_tokens`, `total_tokens`). When a provider reports both parts but no
total, the total is their sum. When a provider omits a count, or any call in the run lacks it,
that total is `unavailable` rather than guessed. `elapsed_ms` is the summed wall-clock time of
the LLM attempts.

To keep a durable history, pass `--token-log <path>` or set `MARK_SKEPTIC_TOKEN_LOG` (the flag
wins). Each run then appends one JSON line, including runs that end in WEAK, SUSPICIOUS or ERROR:

```bash
mark-skeptic --base main --head HEAD --llm-url http://localhost:11434 --llm-model qwen2.5-coder:14b     --token-log ~/.local/state/mark-skeptic/tokens.jsonl
```

Each record has `ts_utc`, `repo`, `head_sha`, `base_ref`, `model`, `api`, `verdict`,
`mutants_proposed`, `mutants_killed`, `calls`, `prompt_tokens`, `completion_tokens`,
`total_tokens` and `elapsed_ms`. Unreported counts are `null`. The ledger never stores prompts,
replies, API keys or endpoint URLs. The file is created if missing and appended under a lock.
Symlinks, directories, FIFOs and unwritable targets are refused with a stderr note; the verdict
and exit code are unchanged.

Summarize a ledger without modifying it:

```bash
mark-skeptic stats --token-log ~/.local/state/mark-skeptic/tokens.jsonl
mark-skeptic stats --json --last 20      # ledger from MARK_SKEPTIC_TOKEN_LOG
```

`stats` groups runs by model and API and reports run, pass (REAL) and fail counts, plus total,
average and median prompt, completion and total tokens and elapsed ms. Runs whose provider did
not report a count are left out of that count's statistics (`known` shows how many runs were
counted). Malformed lines are skipped and counted. `stats` exits 0 on success and 3 when the
ledger is missing, unreadable, a symlink or not a regular file, or no ledger is given.

## Red-first failure causes

When the reverted run does not establish red, the finding ends with `; cause: ...`. The cause
keeps the exception line and, when the output names the failing test, adds it as `(at ...)`:
a pytest node id from `FAILED tests/test_foo.py::test_bar - KeyError: ...`, a pytest
`file.py:line: Error` location, the failing Node TAP test name, or a `file:line` location from
other runners. Host paths are replaced with `<path>`.

## Limitations

- **Generic red-first relies on the exit status only.** It cannot tell an assertion failure
  from a compile or setup failure, so any completed failure (exit `1`..`125` except `124`,
  or `SIGABRT` after a successful `--build-cmd`) on the reverted base counts as red, as long
  as the patched run passes. Use `--build-cmd` so compile errors fail closed, or `--runner
  junit` / `--runner tap` when your tests can write JUnit XML or TAP.
- **`--baseline-count`** uses the pytest `N passed` summary for `pytest` and `generic`,
  validated JUnit XML counts for `java` and `junit`, executed passing TAP points for `tap`,
  and the TAP `# pass` count for a `node` gate command. A generic gate (or a `node` runner
  whose gate command is not a `node` command) that prints no `N passed` summary fails closed
  when `--baseline-count` is set.
- **Inline unit tests** inside production files (for example Rust `#[cfg(test)]` in
  `src/lib.rs`) cannot be separated from the fix by file-level revert.
- **Java / JUnit scope.** `--runner java` verifies unit/integration tests that emit standard
  JUnit XML (Gradle / Maven). It classifies non-assertion exceptions (`<error>` or non-assertion
  `<failure>`) conservatively as incomplete. Minecraft GameTest and headless-server runtime
  verification are not implemented yet and remain a separate follow-up.
- **TypeScript** files can be mutated, but running `.ts` tests under `node --test` needs
  extra setup (a Node version with TypeScript support or a loader).
- **Node case matching uses test names.** Passing TAP lines carry no file location, so tests
  with the same name in different files are told apart only by order of appearance.
- **Binaries in the mutant prompt.** Changed binary files are not classified as tests, so
  they can still appear in the production diff sent to the LLM, although mutants of them are
  rejected. Lockfiles are excluded from the prompt.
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

For Node.js or Java/JVM projects, add `actions/setup-node` or `actions/setup-java` and pass
`--runner` / `--test-cmd` / `--gate-cmd` as needed (for example,
`--runner java --test-cmd './gradlew test --rerun-tasks'`).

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
Real Gradle/Maven JUnit 5 integration tests run when `javac`, `gradle`/`mvn`, and local
cached JUnit 5 jars are available, and skip otherwise.

## License

Apache-2.0. See `LICENSE`.
