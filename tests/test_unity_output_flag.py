"""Unity CLI (-o / --output) result-path parsing in the Unity observer."""
from __future__ import annotations

import importlib
import shlex
from pathlib import Path

import pytest

unity_observer = importlib.import_module("mark_skeptic.unity_observer")

NUNIT_PASS = b"""<?xml version="1.0" encoding="utf-8"?>
<test-run id="2" testcasecount="2" result="Passed" total="2" passed="2" failed="0" inconclusive="0" skipped="0">
  <test-suite type="Assembly" name="Tests.dll" result="Passed">
    <test-suite type="TestFixture" name="PlayerTests" result="Passed">
      <test-case fullname="Game.Tests.PlayerTests.AddsPositive" classname="Game.Tests.PlayerTests" name="AddsPositive" result="Passed"/>
      <test-case fullname="Game.Tests.PlayerTests.AddsZero" classname="Game.Tests.PlayerTests" name="AddsZero" result="Passed"/>
    </test-suite>
  </test-suite>
</test-run>
"""


def _parse(cmd, work, env=None):
    return unity_observer.extract_test_results_path(cmd, work, env)


@pytest.mark.parametrize("cmd", [
    "unity test . --mode EditMode -o /tmp/foo-editmode.xml",
    "unity test . --mode EditMode --output /tmp/foo-editmode.xml",
    "unity test . --mode EditMode --output=/tmp/foo-editmode.xml",
    "unity test . --mode EditMode -o=/tmp/foo-editmode.xml",
    "unity test . --mode EditMode -o '/tmp/foo-editmode.xml'",
    "/opt/unity/bin/unity test . -o /tmp/foo-editmode.xml",
    "unity --quiet test . -o /tmp/foo-editmode.xml",
    "UNITY_FORMAT=json unity test --mode PlayMode -o /tmp/foo-editmode.xml",
    "unity --format json test . -o /tmp/foo-editmode.xml",
    "unity --color never --quiet test . -o /tmp/foo-editmode.xml",
    "cd project && unity test . --mode EditMode -o /tmp/foo-editmode.xml",
    "env UNITY_FORMAT=json unity test . -o /tmp/foo-editmode.xml",
])
def test_unity_cli_output_absolute_path_outside_work(tmp_path, cmd):
    work = tmp_path / "work"
    work.mkdir()
    assert _parse(cmd, work, {}) == Path("/tmp/foo-editmode.xml").resolve()


@pytest.mark.parametrize("flag", ["-o", "--output", "-o=", "--output="])
def test_unity_cli_output_relative_path_resolves_against_work(tmp_path, flag):
    sep = "" if flag.endswith("=") else " "
    cmd = f"unity test . --mode EditMode {flag}{sep}results-editmode.xml"
    assert _parse(cmd, tmp_path, {}) == (tmp_path / "results-editmode.xml").resolve()


def test_unity_cli_output_expands_shell_vars(tmp_path):
    slot = tmp_path / "slot"
    parsed = _parse("unity test . -o ${OUT_DIR:-/tmp}/res.xml", tmp_path, {"OUT_DIR": str(slot)})
    assert parsed == (slot / "res.xml").resolve()


@pytest.mark.parametrize("cmd,expected", [
    ("Unity -batchmode -runTests -testResults results.xml", "results.xml"),
    ("Unity -batchmode -runTests --test-results=reports/r.xml", "reports/r.xml"),
    ("Unity -batchmode -runTests --test-results /tmp/legacy.xml", "/tmp/legacy.xml"),
    ("Unity -batchmode -runTests -testResults=a.xml -testResults b.xml", "b.xml"),
])
def test_existing_test_results_flags_unchanged(tmp_path, cmd, expected):
    want = Path(expected)
    assert _parse(cmd, tmp_path, {}) == (want if want.is_absolute() else tmp_path / want).resolve()


@pytest.mark.parametrize("cmd", [
    "unity test . --mode EditMode",
    "unity test . --mode EditMode -o",
    "unity test . --mode EditMode --output",
    "unity test . --mode EditMode -o=",
    "unity test . --mode EditMode --output=",
    "unity test . --mode EditMode -o --filter Foo",
    "unity test . --mode EditMode --output --filter Foo",
])
def test_unity_cli_output_without_value_is_ignored(tmp_path, cmd):
    assert _parse(cmd, tmp_path, {}) is None


@pytest.mark.parametrize("cmd", [
    "mvn -o -q test",
    "mvn -o test",
    "cc -o test_bin add.c test_add.c",
    "python3 runner.py --output results.xml",
    "pytest -o cache_dir=x",
    "unity build . -o /tmp/build-out",
    "bash tools/run.sh -o out.xml",
    "dotnet test --output results.xml",
    "cd unity && npm test -o out.xml",
    "echo unity test -o out.xml",
])
def test_output_flags_on_unrelated_commands_are_ignored(tmp_path, cmd):
    assert _parse(cmd, tmp_path, {}) is None


def test_unity_cli_last_output_flag_wins(tmp_path):
    cmd = "unity test . -o first.xml --output=second.xml"
    assert _parse(cmd, tmp_path, {}) == (tmp_path / "second.xml").resolve()


def test_explicit_test_results_takes_precedence_over_cli_output(tmp_path):
    cmd = "unity test . -o cli.xml -testResults legacy.xml"
    assert _parse(cmd, tmp_path, {}) == (tmp_path / "legacy.xml").resolve()


def _fake_unity(tmp_path: Path, src: Path | None, dest: Path) -> Path:
    """Create an executable named unity that optionally writes dest, mimicking the CLI."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    exe = bindir / "unity"
    body = "#!/bin/sh\n"
    if src is not None:
        body += f"cp {shlex.quote(str(src))} {shlex.quote(str(dest))}\n"
    body += "exit 0\n"
    exe.write_text(body)
    exe.chmod(0o755)
    return exe


@pytest.mark.parametrize("flag", ["-o", "--output"])
def test_observe_reads_fresh_unity_cli_output_outside_work(tmp_path, flag):
    work = tmp_path / "work"
    work.mkdir()
    src = tmp_path / "fixture-pass.xml"
    src.write_bytes(NUNIT_PASS)
    dest = tmp_path / "geode-editmode.xml"
    exe = _fake_unity(tmp_path, src, dest)
    res = unity_observer.observe(
        work, f"{shlex.quote(str(exe))} test . --mode EditMode {flag} {shlex.quote(str(dest))}", timeout=30,
    )
    assert res.ok and len(res.cases) == 2


def test_observe_rejects_stale_unity_cli_output_outside_work(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    dest = tmp_path / "geode-editmode.xml"
    dest.write_bytes(NUNIT_PASS)
    exe = _fake_unity(tmp_path, None, dest)
    res = unity_observer.observe(work, f"{shlex.quote(str(exe))} test . --mode EditMode -o {shlex.quote(str(dest))}", timeout=30)
    assert res.outcome == "incomplete" and not res.ok
