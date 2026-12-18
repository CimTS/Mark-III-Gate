# Proposal: Native Java / JUnit verification

Status: proposed; this document does not implement or claim Java support.

## Motivation

Java projects can currently invoke Gradle or Maven through the generic runner.
However, its exit-status-only evidence cannot distinguish genuine test failures
from compilation, dependency resolution, setup, or test-discovery failures.
Consequently, it can incorrectly credit a red-first run or a mutant kill.

A native Java runner would help Minecraft Java Edition mod and server-plugin
authors (Fabric, Forge/NeoForge, Paper/Spigot), as well as ordinary JVM projects,
without weakening Mark III's independent evidence requirements.

## Proposed first milestone

- Introduce an explicit `--runner java` (or equivalent native JUnit runner).
  Support explicit targeted commands for Gradle and Maven, including project
  wrappers. Document supported versions and any auto-detection precedence;
  explicit runner selection must win in mixed-language repositories.
- Observe machine-readable JUnit results from the actual invocation, with
  support for standard Gradle test reports and Maven Surefire reports.
  Treat missing, malformed, inconsistent, stale, or ambiguous reports as
  insufficient evidence. Isolate report outputs for each run and do not
  accept pre-existing results.
- Distinguish completed assertion failures from compilation, dependency,
  fixture/lifecycle, discovery, missing-toolchain, timeout, and runner
  failures. Classify ambiguous cases conservatively. Nonzero build status
  alone must never earn behavioral-red or mutant-kill credit.
- Require the same positively identified test cases (including parameterized
  cases where stable identifiers are available) on reverted and patched trees;
  the patched run must pass. Reject zero-test runs, dropped cases, and
  all-skipped runs. Start with verified assertion failures; only extend
  behavioral-exception handling when provenance can be established.
- For mutations, require a clean passing control and matching cases. A surviving
  mutant weakens the verdict; a non-compiling mutant or infrastructure failure
  is not a kill and must not silently improve the verdict.
- Recognize conventional Java production and test sources (including
  `src/main/java` and `src/test/java`); keep test code out of mutation
  targets and mutation prompts. Preserve exact edit scope, scratch identity,
  deterministic report hashing, and existing verdict semantics.
- Support the full-suite gate and a meaningful native baseline count from
  validated test results; keep raw diagnostics and machine-specific paths
  out of deterministic reports.
- Keep deterministic-only runs usable locally without an LLM or an external
  service. If an LLM is used, it proposes mutations only.

## Acceptance evidence

Add red-first regression fixtures that exercise the existing false-credit
behavior and demonstrate the native runner closes it. Include:

- A real Java/JUnit bug fix with failing reverted tests and passing patched tests.
- A reverted tree that fails compilation, not a test assertion.
- An assertion-killing mutant, a surviving mutant, and a non-compiling mutant.
- Test discovery failure, zero tests, all-skipped tests, missing/stale reports,
  mismatched test identities, and a failing full-suite gate.
- Gradle and Maven integration fixtures using actual test processes, with
  clearly documented JDK/build-tool prerequisites and local dependency
  availability. Synthetic parser fixtures supplement, not replace, real runs.
- Deterministic repeated reports and regression coverage for existing runners.
- Updated CLI help, README, agent skill and CI examples.

Report actual test results and any skipped integration tests; do not advertise
Minecraft-specific runtime verification until it has been demonstrated.

## Follow-up: Minecraft runtime tests

Once JUnit verification is reliable, investigate Minecraft GameTest and
headless server integration as separate adapters. A passing unit-test suite
does not establish in-world gameplay correctness. Keep Minecraft-specific
dependencies, server startup, world state, and runtime test failures separate
from generic Java support.

## Non-goals

No requirement to launch Minecraft in the initial milestone, rewrite the
existing Python/Node/generic runners, introduce a cloud dependency, or treat
build errors as successful mutation kills.
