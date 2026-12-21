"""Unit, boundary, and end-to-end CTest observer tests.

New modules are loaded via importlib after asserting presence so red-first runs on base
revisions fail cleanly with AssertionError rather than a collection-time ImportError.
"""
from __future__ import annotations

import importlib
import importlib.util
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from mark_skeptic import cli, gate, llm, mutants, red_first
from mark_skeptic.models import MutantSpec


def _load_ctest_observer():
    assert importlib.util.find_spec("mark_skeptic.ctest_observer") is not None, (
        "mark_skeptic.ctest_observer module is missing"
    )
    return importlib.import_module("mark_skeptic.ctest_observer")


def _xml(body: str, *, attrs: str = "") -> bytes:
    extra = f" {attrs}" if attrs else ""
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<testsuite name="core"{extra}>
{body}
</testsuite>
""".encode()


# ---------- Classification unit & boundary tests ----------


def test_ctest_runner_registered_and_auto_selected():
    assert "ctest" in cli.RUNNERS
    assert cli.select_runner("auto", ("src/rules.cpp",), "ctest --test-dir build") == "ctest"
    assert cli.select_runner("auto", ("src/rules.cpp",), "/usr/bin/ctest --test-dir build") == "ctest"
    assert cli.select_runner("auto", ("src/rules.cpp",), "env FOO=1 ctest --test-dir build") == "ctest"
    assert cli.select_runner("ctest", ("src/rules.cpp",), "custom-wrapper.sh") == "ctest"


@pytest.mark.parametrize("declared", [
    'tests="1"', 'failures="1"', 'errors="1"', 'skipped="1"', 'tests="unknown"', 'tests="²"',
])
def test_xml_wrapper_counts_must_match_all_suites(declared):
    from mark_skeptic import java_observer, junit_observer

    obs = _load_ctest_observer()
    suites = (
        '<testsuite tests="1"><testcase name="first" classname="Score" status="run"/></testsuite>'
        '<testsuite tests="1"><testcase name="second" classname="Score" status="run"/></testsuite>'
    )
    invalid = f"<testsuites {declared}>{suites}</testsuites>".encode()
    valid = f'<testsuites tests="2" failures="0">{suites}</testsuites>'.encode()
    assert obs.classify_ctest_xml(0, "", valid).ok
    assert obs.classify_ctest_xml(0, "", invalid).outcome == "incomplete"
    for runner in (junit_observer, java_observer):
        assert runner.classify_junit_xml(0, "", [("a.xml", valid)]).ok
        assert runner.classify_junit_xml(0, "", [("a.xml", invalid)]).outcome == "incomplete"


def test_xml_aggregate_is_per_document_and_includes_skipped_cases():
    from mark_skeptic import junit_observer

    def document(name):
        return (f'<testsuites tests="2" skipped="1"><testsuite name="{name}">'
                '<testcase name="a"/><testcase name="b"><skipped/></testcase></testsuite></testsuites>').encode()

    documents = [(name, document(name)) for name in ("one", "two")]
    result = junit_observer.classify_junit_xml(0, "", documents)
    assert result.ok and result.cases == {"one#a", "two#a"}


@pytest.mark.parametrize("status", ["timeout", "error"])
def test_incomplete_case_status_cannot_earn_a_pass(status):
    from mark_skeptic import junit_observer

    doc = _xml(f'<testcase classname="Score" name="case" status="{status}"/>')
    assert _load_ctest_observer().classify_ctest_xml(0, "", doc).outcome == "incomplete"
    assert junit_observer.classify_junit_xml(0, "", [("a.xml", doc)]).outcome == "incomplete"


def test_classify_pass_and_genuine_assertion_failure():
    obs = _load_ctest_observer()
    passing = _xml(
        '<testcase name="core.dash_exact" classname="core.dash_exact" time="0.001" status="run"/>'
        '<testcase name="core.dash_above" classname="core.dash_above" time="0.001" status="run"/>',
        attrs='tests="2" failures="0" disabled="0" skipped="0"',
    )
    res_pass = obs.classify_ctest_xml(0, "2/2 passed", passing)
    assert res_pass.ok
    assert res_pass.outcome == "pass"
    assert res_pass.cases == frozenset({"core.dash_exact#core.dash_exact", "core.dash_above#core.dash_above"})

    failing = _xml(
        '<testcase name="core.dash_exact" classname="core.dash_exact" time="0.001" status="fail">'
        '<failure message="Failed"/>'
        '<system-out>Expected dash to succeed when stamina == cost</system-out>'
        "</testcase>"
        '<testcase name="core.dash_above" classname="core.dash_above" time="0.001" status="run"/>',
        attrs='tests="2" failures="1" disabled="0" skipped="0"',
    )
    res_fail = obs.classify_ctest_xml(8, "1/2 failed", failing)
    assert not res_fail.ok
    assert res_fail.outcome == "assertion"
    assert res_fail.cases == frozenset({"core.dash_exact#core.dash_exact", "core.dash_above#core.dash_above"})

    # rc=0 with a failure in XML must fail closed as incomplete.
    assert obs.classify_ctest_xml(0, "bad rc", failing).outcome == "incomplete"
    # nonzero rc with 0 failures in XML must fail closed as incomplete.
    assert obs.classify_ctest_xml(8, "no failure tag", passing).outcome == "incomplete"


@pytest.mark.parametrize(
    "failure_msg",
    [
        "Timeout",
        "SEGFAULT",
        "SIGABRT",
        "Subprocess aborted",
        "Exception: SegFault",
        "Exception: Other",
        "Not Run",
    ],
)
def test_classify_rejects_timeouts_signals_and_crashes(failure_msg: str):
    obs = _load_ctest_observer()
    doc = _xml(
        '<testcase name="core.crash" classname="core.crash" time="0.05" status="fail">'
        f'<failure message="{failure_msg}"/>'
        "</testcase>",
        attrs='tests="1" failures="1" disabled="0" skipped="0"',
    )
    res = obs.classify_ctest_xml(8, failure_msg, doc)
    assert res.outcome == "incomplete"
    assert not res.cases


def test_classify_rejects_error_skipped_disabled_zero_and_duplicates():
    obs = _load_ctest_observer()

    # <error> entry
    with_error = _xml(
        '<testcase name="core.a" classname="core.a" status="fail"><error message="boom"/></testcase>',
        attrs='tests="1" failures="0" errors="1"',
    )
    assert obs.classify_ctest_xml(8, "", with_error).outcome == "incomplete"

    # <skipped/> child
    with_skipped = _xml(
        '<testcase name="core.a" classname="core.a" status="run"/>'
        '<testcase name="core.b" classname="core.b" status="notrun"><skipped/></testcase>',
        attrs='tests="2" failures="0" skipped="1"',
    )
    assert obs.classify_ctest_xml(0, "", with_skipped).outcome == "incomplete"

    # CTest disabled="1" and status="disabled"
    with_disabled = _xml(
        '<testcase name="core.a" classname="core.a" status="run"/>'
        '<testcase name="core.b" classname="core.b" status="disabled"/>',
        attrs='tests="2" failures="0" disabled="1" skipped="0"',
    )
    assert obs.classify_ctest_xml(0, "", with_disabled).outcome == "incomplete"

    # 0 test cases
    empty_suite = _xml("", attrs='tests="0" failures="0"')
    assert obs.classify_ctest_xml(0, "", empty_suite).outcome == "incomplete"

    # Duplicate case IDs
    dup_cases = _xml(
        '<testcase name="core.a" classname="core.a" status="run"/>'
        '<testcase name="core.a" classname="core.a" status="run"/>',
        attrs='tests="2" failures="0"',
    )
    assert obs.classify_ctest_xml(0, "", dup_cases).outcome == "incomplete"

    # Suite count mismatch
    mismatch = _xml(
        '<testcase name="core.a" classname="core.a" status="run"/>',
        attrs='tests="2" failures="0"',
    )
    assert obs.classify_ctest_xml(0, "", mismatch).outcome == "incomplete"

    # status="fail" without <failure> child
    missing_fail_tag = _xml(
        '<testcase name="core.a" classname="core.a" status="fail"/>',
        attrs='tests="1" failures="0"',
    )
    assert obs.classify_ctest_xml(8, "", missing_fail_tag).outcome == "incomplete"

    # timed_out=True and bad exit codes
    valid = _xml('<testcase name="core.a" classname="core.a" status="run"/>', attrs='tests="1" failures="0"')
    assert obs.classify_ctest_xml(0, "", valid, timed_out=True).outcome == "incomplete"
    assert obs.classify_ctest_xml(-11, "", valid).outcome == "incomplete"
    assert obs.classify_ctest_xml(127, "", valid).outcome == "incomplete"
    assert obs.classify_ctest_xml(139, "", valid).outcome == "incomplete"


def test_classify_rejects_dtd_entities_and_oversize():
    obs = _load_ctest_observer()
    dtd = (
        b'<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe "bar">]>'
        b'<testsuite tests="1"><testcase name="a" status="run"/></testsuite>'
    )
    assert obs.classify_ctest_xml(0, "", dtd).outcome == "incomplete"

    entity = b'<?xml version="1.0"?><!ENTITY x "y"><testsuite tests="1"><testcase name="a" status="run"/></testsuite>'
    assert obs.classify_ctest_xml(0, "", entity).outcome == "incomplete"

    # Exact size boundary: MAX_XML_BYTES + 1 rejected.
    oversize = b" " * (obs.MAX_XML_BYTES + 1)
    assert obs.classify_ctest_xml(0, "", oversize).outcome == "incomplete"
    assert obs.classify_ctest_xml(0, "", b"").outcome == "incomplete"
    assert obs.classify_ctest_xml(0, "", b"<not-xml").outcome == "incomplete"


def test_read_junit_file_rejects_symlink_traversal_stale_and_oversize(tmp_path: Path):
    obs = _load_ctest_observer()
    results = tmp_path / "results"
    results.mkdir()
    outside = tmp_path / "outside.xml"
    payload = _xml('<testcase name="core.a" classname="core.a" status="run"/>', attrs='tests="1" failures="0"')
    outside.write_bytes(payload)

    floor_ns = time.time_ns() - 10_000_000

    # Valid fresh regular file succeeds.
    good = results / "ctest.xml"
    good.write_bytes(payload)
    assert obs.read_junit_file(results, good, floor_ns) == payload

    # Symlink file rejected.
    link = results / "link.xml"
    link.symlink_to(outside)
    assert obs.read_junit_file(results, link, floor_ns) is None

    # Symlink results dir rejected.
    link_dir = tmp_path / "link_dir"
    link_dir.symlink_to(results)
    assert obs.read_junit_file(link_dir, link_dir / "ctest.xml", floor_ns) is None

    # Path traversal outside results dir rejected.
    assert obs.read_junit_file(results, results / ".." / "outside.xml", floor_ns) is None

    # Stale mtime rejected.
    stale = results / "stale.xml"
    stale.write_bytes(payload)
    old_ns = floor_ns - 5_000_000_000
    os.utime(stale, ns=(old_ns, old_ns))
    assert obs.read_junit_file(results, stale, floor_ns) is None

    # Oversize file rejected (exact MAX_XML_BYTES + 1).
    big = results / "big.xml"
    big.write_bytes(b"x" * (obs.MAX_XML_BYTES + 1))
    assert obs.read_junit_file(results, big, floor_ns) is None

    # Missing file rejected.
    assert obs.read_junit_file(results, results / "missing.xml", floor_ns) is None


def test_observe_rejects_user_output_junit_override(tmp_path: Path):
    obs = _load_ctest_observer()
    res = obs.observe(tmp_path, "ctest --test-dir build --output-junit /tmp/evil.xml", timeout=10)
    assert res.outcome == "incomplete"
    res_empty = obs.observe(tmp_path, "   ", timeout=10)
    assert res_empty.outcome == "unsupported"


# ---------- End-to-end CMake + Ninja + Clang++ + CTest TryDash fixture ----------


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def _create_trydash_repo(repo: Path, *, with_exact_boundary_test: bool = True,
                         base_compile_error: bool = False) -> str:
    """Create a self-contained C++20 TryDash(state, cost) repo with one CTest case per test."""
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")

    (repo / "src").mkdir()
    (repo / "tests").mkdir()

    (repo / "CMakeLists.txt").write_text(
        """cmake_minimum_required(VERSION 3.20)
project(stamina_rules CXX)
set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
enable_testing()

add_executable(test_stamina tests/test_stamina.cpp src/stamina.cpp)
target_include_directories(test_stamina PRIVATE src)

add_test(NAME core.dash_above COMMAND test_stamina dash_above)
add_test(NAME core.dash_below COMMAND test_stamina dash_below)
add_test(NAME core.dash_exact COMMAND test_stamina dash_exact)
add_test(NAME core.dash_cooldown COMMAND test_stamina dash_cooldown)
add_test(NAME core.dash_invalid_cost COMMAND test_stamina dash_invalid_cost)
"""
    )

    (repo / "src" / "stamina.hpp").write_text(
        """#pragma once

struct StaminaState {
    int stamina = 0;
    int cooldown = 0;
    int dash_events = 0;
};

bool TryDash(StaminaState& state, int cost);
"""
    )

    if base_compile_error:
        base_cpp = '#include "stamina.hpp"\nbool TryDash(StaminaState& state, int cost) { return broken_symbol; }\n'
    else:
        # Base has the > bug: rejects stamina == cost.
        base_cpp = """#include "stamina.hpp"

bool TryDash(StaminaState& state, int cost) {
    if (cost <= 0 || state.cooldown > 0) {
        return false;
    }
    if (state.stamina > cost) {
        state.stamina -= cost;
        state.dash_events += 1;
        return true;
    }
    return false;
}
"""
    (repo / "src" / "stamina.cpp").write_text(base_cpp)

    exact_body = (
        """        StaminaState s{10, 0, 0};
        if (!TryDash(s, 10) || s.stamina != 0 || s.dash_events != 1) {
            std::cerr << "FAIL: exact stamina dash should succeed and spend once\\n";
            return 1;
        }
        return 0;"""
        if with_exact_boundary_test
        else """        StaminaState s{20, 0, 0};
        if (!TryDash(s, 10) || s.stamina != 10) {
            return 1;
        }
        return 0;"""
    )

    (repo / "tests" / "test_stamina.cpp").write_text(
        f"""#include "stamina.hpp"
#include <cstring>
#include <iostream>

int main(int argc, char** argv) {{
    if (argc < 2) return 2;
    const char* name = argv[1];
    if (std::strcmp(name, "dash_above") == 0) {{
        StaminaState s{{15, 0, 0}};
        if (!TryDash(s, 10) || s.stamina != 5 || s.dash_events != 1) return 1;
        return 0;
    }}
    if (std::strcmp(name, "dash_below") == 0) {{
        StaminaState s{{9, 0, 0}};
        if (TryDash(s, 10) || s.stamina != 9 || s.dash_events != 0) return 1;
        return 0;
    }}
    if (std::strcmp(name, "dash_exact") == 0) {{
{exact_body}
    }}
    if (std::strcmp(name, "dash_cooldown") == 0) {{
        StaminaState s{{20, 1, 0}};
        if (TryDash(s, 10) || s.stamina != 20 || s.dash_events != 0) return 1;
        return 0;
    }}
    if (std::strcmp(name, "dash_invalid_cost") == 0) {{
        StaminaState s{{20, 0, 0}};
        if (TryDash(s, 0) || TryDash(s, -5) || s.stamina != 20 || s.dash_events != 0) return 1;
        return 0;
    }}
    return 2;
}}
"""
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    base_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()

    # Patched revision: fixes > to >=.
    (repo / "src" / "stamina.cpp").write_text(
        """#include "stamina.hpp"

bool TryDash(StaminaState& state, int cost) {
    if (cost <= 0 || state.cooldown > 0) {
        return false;
    }
    if (state.stamina >= cost) {
        state.stamina -= cost;
        state.dash_events += 1;
        return true;
    }
    return false;
}
"""
    )
    _git(repo, "add", "src/stamina.cpp")
    _git(repo, "commit", "-m", "fix exact stamina boundary")
    return base_sha


_NEED_CPP_TOOLS = pytest.mark.skipif(
    not all(shutil.which(t) for t in ("cmake", "ninja", "ctest", "clang++")),
    reason="cmake/ninja/ctest/clang++ required",
)

_BUILD_CMD = "cmake -S . -B build -G Ninja -DCMAKE_CXX_COMPILER=clang++ && cmake --build build"
_TEST_CMD = "ctest --test-dir build --output-on-failure"


@_NEED_CPP_TOOLS
def test_e2e_trydash_red_first_gate_crash_and_boundary_mutants(tmp_path: Path):
    assert "ctest" in cli.RUNNERS
    repo = tmp_path / "repo"
    base_sha = _create_trydash_repo(repo, with_exact_boundary_test=True)

    # 1. Gate passes with 5 cases.
    gate_res = gate.run_gate(
        repo, _TEST_CMD, timeout=60, baseline_count=5, runner="ctest", build_cmd=_BUILD_CMD, build_timeout=60,
    )
    assert gate_res.passed, gate_res.detail
    assert gate_res.count == 5

    # 2. Red-first passes: reverting >= to > fails exact-cost assertion cleanly.
    rf = red_first.check(
        repo, base_sha, ("src/stamina.cpp",), _TEST_CMD, timeout=60,
        runner="ctest", build_cmd=_BUILD_CMD, build_timeout=60,
    )
    assert rf.applicable and rf.red and rf.green, rf
    assert rf.reverted_outcome == "assertion"
    assert rf.cases == 5

    # 3. Crashing mutants (abort / trap) get ZERO kill credit (status == "error").
    crash_specs = [
        MutantSpec(
            "m_abort", "src/stamina.cpp",
            "if (state.stamina >= cost) {",
            "if (state.stamina >= cost) { __builtin_trap();",
        ),
        MutantSpec(
            "m_boundary", "src/stamina.cpp",
            "if (state.stamina >= cost) {",
            "if (state.stamina > cost) {",
        ),
    ]
    m_res = mutants.run_mutants(
        crash_specs, ("src/stamina.cpp",), repo, tmp_path / "scratch-strong",
        _TEST_CMD, base_sha, timeout=60, runner="ctest",
        build_cmd=_BUILD_CMD, build_timeout=60, mutant_workers=1,
    )
    by_id = {r.spec.id: r for r in m_res}
    assert by_id["m_abort"].status == "error", by_id["m_abort"]
    assert by_id["m_boundary"].status == "killed", by_id["m_boundary"]


@_NEED_CPP_TOOLS
def test_e2e_trydash_compile_failure_on_base_is_incomplete(tmp_path: Path):
    assert "ctest" in cli.RUNNERS
    repo = tmp_path / "repo_bad_base"
    base_sha = _create_trydash_repo(repo, with_exact_boundary_test=True, base_compile_error=True)

    rf = red_first.check(
        repo, base_sha, ("src/stamina.cpp",), _TEST_CMD, timeout=60,
        runner="ctest", build_cmd=_BUILD_CMD, build_timeout=60,
    )
    assert rf.applicable
    assert not rf.red
    assert rf.reverted_outcome == "incomplete"
    assert rf.green


@_NEED_CPP_TOOLS
def test_e2e_trydash_weak_tests_let_boundary_mutant_survive(tmp_path: Path):
    assert "ctest" in cli.RUNNERS
    repo = tmp_path / "repo_weak"
    base_sha = _create_trydash_repo(repo, with_exact_boundary_test=False)

    spec = [MutantSpec("m_boundary", "src/stamina.cpp", "if (state.stamina >= cost) {", "if (state.stamina > cost) {")]
    m_res = mutants.run_mutants(
        spec, ("src/stamina.cpp",), repo, tmp_path / "scratch-weak",
        _TEST_CMD, base_sha, timeout=60, runner="ctest",
        build_cmd=_BUILD_CMD, build_timeout=60, mutant_workers=1,
    )
    assert len(m_res) == 1
    assert m_res[0].status == "survived", m_res[0]


def test_case_set_identity_rejects_renamed_or_dropped_cases(tmp_path: Path, monkeypatch):
    obs = _load_ctest_observer()
    reverted_xml = _xml(
        '<testcase name="core.renamed" classname="core.renamed" status="fail"><failure message="Failed"/></testcase>'
        '<testcase name="core.b" classname="core.b" status="run"/>',
        attrs='tests="2" failures="1" disabled="0" skipped="0"',
    )
    restored_xml = _xml(
        '<testcase name="core.a" classname="core.a" status="run"/>'
        '<testcase name="core.b" classname="core.b" status="run"/>',
        attrs='tests="2" failures="0" disabled="0" skipped="0"',
    )
    runs = iter([
        obs.classify_ctest_xml(8, "fail", reverted_xml),
        obs.classify_ctest_xml(0, "pass", restored_xml),
    ])
    monkeypatch.setattr(red_first, "revert_fix", lambda *a, **kw: ("src/stamina.cpp",))
    monkeypatch.setattr(red_first, "restore", lambda *a, **kw: None)
    monkeypatch.setattr(red_first, "run_tests", lambda *a, **kw: next(runs))

    rf = red_first.check(tmp_path, "base", ("src/stamina.cpp",), "ctest", runner="ctest")
    assert rf.applicable
    assert not rf.red
    assert not rf.green
    assert "collection changed" in rf.detail


# ---------- C++ LLM mutant prompt guidance ----------


def test_llm_cpp_mutant_guidance_included_only_for_cpp_prod_diffs():
    assert hasattr(llm, "mutant_prompt")
    cpp_diff = (
        "diff --git a/src/stamina.cpp b/src/stamina.cpp\n"
        "--- a/src/stamina.cpp\n"
        "+++ b/src/stamina.cpp\n"
        "@@ -1,3 +1,3 @@\n"
        "-if (state.stamina > cost) {\n"
        "+if (state.stamina >= cost) {\n"
    )
    py_diff = (
        "diff --git a/src/stamina.py b/src/stamina.py\n"
        "--- a/src/stamina.py\n"
        "+++ b/src/stamina.py\n"
        "@@ -1,3 +1,3 @@\n"
        "-if stamina > cost:\n"
        "+if stamina >= cost:\n"
    )
    cpp_test_only_diff = (
        "diff --git a/tests/test_stamina.cpp b/tests/test_stamina.cpp\n"
        "--- a/tests/test_stamina.cpp\n"
        "+++ b/tests/test_stamina.cpp\n"
        "@@ -1,2 +1,2 @@\n"
        "-return 1;\n"
        "+return 0;\n"
    )

    captured: list[str] = []

    def fake_chat(prompt, schema, url, model, **kwargs):
        captured.append(prompt)
        return {"mutants": [{"path": "src/stamina.cpp", "old": "a", "new": "b"}]}

    orig_chat = llm.chat
    llm.chat = fake_chat
    try:
        llm.propose_mutants(cpp_diff, "http://127.0.0.1:11434", "m", runner="ctest")
        llm.propose_mutants(py_diff, "http://127.0.0.1:11434", "m", runner="pytest")
        llm.propose_mutants(cpp_test_only_diff, "http://127.0.0.1:11434", "m", runner="ctest")
    finally:
        llm.chat = orig_chat

    assert len(captured) == 3
    cpp_prompt, py_prompt, test_only_prompt = captured
    assert "undefined behavior" in cpp_prompt.lower()
    assert "#include" in cpp_prompt
    assert "undefined behavior" not in py_prompt.lower()
    assert "undefined behavior" not in test_only_prompt.lower()


def test_classify_testsuites_wrapper_and_edge_cases():
    obs = _load_ctest_observer()
    wrapped = (
        b'<?xml version="1.0"?><testsuites><testsuite name="suite1" tests="1" failures="0">'
        b'<testcase name="case_only" status="run"/></testsuite></testsuites>'
    )
    res = obs.classify_ctest_xml(0, "ok", wrapped)
    assert res.ok and res.cases == frozenset({"suite1#case_only"})

    assert obs.classify_ctest_xml(0, "", b"<testsuites/>").outcome == "incomplete"
    assert obs.classify_ctest_xml(0, "", b"<other/>").outcome == "incomplete"
    no_name = _xml('<testcase name="" status="run"/>', attrs='tests="1" failures="0"')
    assert obs.classify_ctest_xml(0, "", no_name).outcome == "incomplete"


def test_read_junit_file_empty_and_non_dir(tmp_path: Path):
    obs = _load_ctest_observer()
    results = tmp_path / "results"
    results.mkdir()
    empty = results / "empty.xml"
    empty.write_bytes(b"")
    floor_ns = time.time_ns() - 10_000_000
    assert obs.read_junit_file(results, empty, floor_ns) is None
    not_dir = tmp_path / "plain.txt"
    not_dir.write_text("x")
    assert obs.read_junit_file(not_dir, not_dir, floor_ns) is None


def test_observe_shell_wrapper_uses_env_junit_path(tmp_path: Path):
    obs = _load_ctest_observer()
    xml_bytes = _xml('<testcase name="w.ok" status="run"/>', attrs='tests="1" failures="0"')
    script = tmp_path / "emit_junit.py"
    script.write_text(
        "import os, pathlib\n"
        f"pathlib.Path(os.environ['MARK_SKEPTIC_CTEST_JUNIT']).write_bytes({xml_bytes!r})\n"
    )
    res = obs.observe(tmp_path, f"python3 {script}", timeout=10)
    assert res.ok and res.cases == frozenset({"core#w.ok"})
