"""Compound Unity commands (several `unity test` runs joined by shell operators) report every result file."""
from __future__ import annotations

import importlib
import os
import shlex
from pathlib import Path

unity_observer = importlib.import_module("mark_skeptic.unity_observer")


def _xml(cases: dict[str, str]) -> bytes:
    passed = sum(1 for r in cases.values() if r == "Passed")
    failed = len(cases) - passed
    body = "".join(
        f'<test-case fullname="{name}" classname="{name.rsplit(".", 1)[0]}" name="{name.rsplit(".", 1)[1]}" '
        f'result="{result}">' + ("<failure><message>Expected: True But was: False</message></failure>" if result != "Passed" else "")
        + "</test-case>"
        for name, result in cases.items()
    )
    result = "Failed(Child)" if failed else "Passed"
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        f'<test-run id="2" testcasecount="{len(cases)}" result="{result}" total="{len(cases)}" passed="{passed}" '
        f'failed="{failed}" inconclusive="0" skipped="0">{body}</test-run>\n'
    ).encode()


def _fake_cli(tmp_path: Path, runs: dict[str, tuple[bytes, int]]) -> Path:
    """Fake `unity` CLI: picks a fixture and exit code from the --mode argument."""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    exe = bindir / "unity"
    lines = ["#!/bin/sh", 'mode=""; out=""', 'while [ $# -gt 0 ]; do',
             '  case "$1" in --mode) mode="$2"; shift;; -o|--output) out="$2"; shift;; esac', '  shift', 'done',
             'case "$mode" in']
    for mode, (data, rc) in runs.items():
        fixture = tmp_path / f"fixture-{mode}.xml"
        fixture.write_bytes(data)
        lines.append(f'  {mode}) cp {shlex.quote(str(fixture))} "$out"; exit {rc};;')
    lines += ["esac", "exit 0"]
    exe.write_text("\n".join(lines) + "\n")
    exe.chmod(0o755)
    return exe


def _compound(exe: Path) -> str:
    q = shlex.quote(str(exe))
    return f"{q} test . --mode EditMode -o results-editmode.xml && {q} test . --mode PlayMode -o results-playmode.xml"


def test_compound_paths_are_all_extracted(tmp_path):
    cmd = "unity test . --mode EditMode -o results-editmode.xml && unity test . --mode PlayMode -o results-playmode.xml"
    assert unity_observer.extract_test_results_paths(cmd, tmp_path, {}) == (
        (tmp_path / "results-editmode.xml").resolve(),
        (tmp_path / "results-playmode.xml").resolve(),
    )
    assert unity_observer.extract_test_results_paths("unity test . --mode EditMode -o results-editmode.xml", tmp_path, {}) == ()


def test_compound_all_pass(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    exe = _fake_cli(tmp_path, {
        "EditMode": (_xml({"Game.EditTests.A": "Passed", "Game.EditTests.B": "Passed"}), 0),
        "PlayMode": (_xml({"Game.PlayTests.C": "Passed"}), 0),
    })
    res = unity_observer.observe(work, _compound(exe), timeout=30)
    assert res.outcome == "pass", res
    assert len(res.cases) == 3


def test_compound_playmode_failure_is_seen(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    exe = _fake_cli(tmp_path, {
        "EditMode": (_xml({"Game.EditTests.A": "Passed"}), 0),
        "PlayMode": (_xml({"Game.PlayTests.C": "Failed"}), 8),
    })
    res = unity_observer.observe(work, _compound(exe), timeout=30)
    assert res.outcome == "assertion", res


def test_compound_editmode_failure_short_circuits_playmode(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    exe = _fake_cli(tmp_path, {
        "EditMode": (_xml({"Game.EditTests.A": "Failed"}), 8),
        "PlayMode": (_xml({"Game.PlayTests.C": "Passed"}), 0),
    })
    res = unity_observer.observe(work, _compound(exe), timeout=30)
    assert res.outcome == "assertion", res


def test_compound_shared_case_names_across_modes(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    exe = _fake_cli(tmp_path, {
        "EditMode": (_xml({"Game.EditTests.A": "Passed"}), 0),
        "PlayMode": (_xml({"Game.EditTests.A": "Passed", "Game.PlayTests.C": "Failed"}), 8),
    })
    res = unity_observer.observe(work, _compound(exe), timeout=30)
    assert res.outcome == "assertion", res


def test_compound_stale_playmode_report_is_not_reused(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    stale = work / "results-playmode.xml"
    stale.write_bytes(_xml({"Game.PlayTests.C": "Passed"}))
    old = 1_600_000_000
    os.utime(stale, (old, old))
    exe = _fake_cli(tmp_path, {
        "EditMode": (_xml({"Game.EditTests.A": "Failed"}), 8),
        "PlayMode": (_xml({"Game.PlayTests.C": "Passed"}), 0),
    })
    res = unity_observer.observe(work, _compound(exe), timeout=30)
    assert res.outcome == "assertion", res


def test_compound_zero_exit_with_missing_report_is_incomplete(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    exe = _fake_cli(tmp_path, {
        "EditMode": (_xml({"Game.EditTests.A": "Passed"}), 0),
    })
    q = shlex.quote(str(exe))
    cmd = f"{q} test . --mode EditMode -o results-editmode.xml; {q} test . --mode PlayMode -o results-playmode.xml"
    res = unity_observer.observe(work, cmd, timeout=30)
    assert res.outcome == "incomplete", res
