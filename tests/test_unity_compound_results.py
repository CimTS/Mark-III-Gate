"""Compound Unity commands (several `unity test` runs joined by shell operators) report every result file."""
from __future__ import annotations

import importlib
import os
import shlex
import subprocess
from pathlib import Path

from mark_skeptic import mutants, red_first
from mark_skeptic.models import MutantSpec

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


def _fake_cli(tmp_path: Path, runs: dict[str, tuple[bytes | None, int]], *,
              stdout_by_mode: dict[str, str] | None = None,
              marker_dir: Path | None = None,
              sleep_by_mode: dict[str, float] | None = None) -> Path:
    """Fake `unity` CLI: picks a fixture and exit code from the --mode argument."""
    bindir = tmp_path / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    exe = bindir / "unity"
    lines = ["#!/bin/sh", 'mode=""; out=""', 'while [ $# -gt 0 ]; do',
             '  case "$1" in --mode) mode="$2"; shift;; -o|--output) out="$2"; shift;; esac', '  shift', 'done',
             'case "$mode" in']
    for mode, (data, rc) in runs.items():
        steps: list[str] = []
        if marker_dir is not None:
            steps.append(f"touch {shlex.quote(str(marker_dir / f'ran-{mode}'))}")
        if sleep_by_mode and mode in sleep_by_mode:
            steps.append(f"sleep {sleep_by_mode[mode]}")
        if stdout_by_mode and mode in stdout_by_mode:
            steps.append(f"printf '%s\n' {shlex.quote(stdout_by_mode[mode])}")
        if data is not None:
            fixture = tmp_path / f"fixture-{mode}.xml"
            fixture.write_bytes(data)
            steps.append(f'cp {shlex.quote(str(fixture))} "$out"')
        steps.append(f"exit {rc}")
        lines.append(f"  {mode}) {'; '.join(steps)};;")
    lines += ["esac", "exit 0"]
    exe.write_text("\n".join(lines) + "\n")
    exe.chmod(0o755)
    return exe


def _compound(exe: Path) -> str:
    q = shlex.quote(str(exe))
    return f"{q} test . --mode EditMode -o results-editmode.xml && {q} test . --mode PlayMode -o results-playmode.xml"


def _git(repo: Path, *args: str) -> str:
    p = subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)
    return p.stdout.strip()


def _make_unity_git_repo(tmp_path: Path) -> tuple[Path, str, str, Path]:
    """Create a tiny Unity-shaped git repo where EditMode fails on base and passes on head."""
    repo = tmp_path / "repo"
    (repo / "Assets" / "Scripts").mkdir(parents=True)
    (repo / "Assets" / "Tests" / "EditMode").mkdir(parents=True)
    (repo / "Assets" / "Tests" / "PlayMode").mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")

    prod = repo / "Assets" / "Scripts" / "Layout.cs"
    edit_test = repo / "Assets" / "Tests" / "EditMode" / "LayoutEditTests.cs"
    play_test = repo / "Assets" / "Tests" / "PlayMode" / "LayoutPlayTests.cs"

    prod.write_text("public static class Layout { public const int Margin = 0; }\n")
    edit_test.write_text("// existing edit tests\n")
    play_test.write_text("// existing play tests\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")

    prod.write_text("public static class Layout { public const int Margin = 20; }\n")
    edit_test.write_text("// existing edit tests\n// MarginPositive\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "fix margin")
    head = _git(repo, "rev-parse", "HEAD")

    bindir = tmp_path / "repo-bin"
    bindir.mkdir()
    exe = bindir / "unity"
    exe.write_text(
        "#!/bin/sh\n"
        'mode=""; out=""\n'
        'while [ $# -gt 0 ]; do\n'
        '  case "$1" in --mode) mode="$2"; shift;; -o|--output) out="$2"; shift;; esac\n'
        '  shift\n'
        'done\n'
        'if [ "$mode" = "EditMode" ]; then\n'
        '  if grep -q "Margin = 20" Assets/Scripts/Layout.cs; then\n'
        '    cat > "$out" <<EOF\n'
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<test-run id="2" testcasecount="2" result="Passed" total="2" passed="2" failed="0" inconclusive="0" skipped="0">\n'
        '  <test-case fullname="Game.EditTests.Existing" classname="Game.EditTests" name="Existing" result="Passed"/>\n'
        '  <test-case fullname="Game.EditTests.MarginPositive" classname="Game.EditTests" name="MarginPositive" result="Passed"/>\n'
        '</test-run>\n'
        'EOF\n'
        '    exit 0\n'
        '  else\n'
        '    cat > "$out" <<EOF\n'
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<test-run id="2" testcasecount="2" result="Failed(Child)" total="2" passed="1" failed="1" inconclusive="0" skipped="0">\n'
        '  <test-case fullname="Game.EditTests.Existing" classname="Game.EditTests" name="Existing" result="Passed"/>\n'
        '  <test-case fullname="Game.EditTests.MarginPositive" classname="Game.EditTests" name="MarginPositive" result="Failed"><failure><message>Expected: 20 But was: 0</message></failure></test-case>\n'
        '</test-run>\n'
        'EOF\n'
        '    exit 8\n'
        '  fi\n'
        'fi\n'
        'if [ "$mode" = "PlayMode" ]; then\n'
        '  cat > "$out" <<EOF\n'
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<test-run id="2" testcasecount="1" result="Passed" total="1" passed="1" failed="0" inconclusive="0" skipped="0">\n'
        '  <test-case fullname="Game.PlayTests.TapOutside" classname="Game.PlayTests" name="TapOutside" result="Passed"/>\n'
        '</test-run>\n'
        'EOF\n'
        '  exit 0\n'
        'fi\n'
        'exit 1\n'
    )
    exe.chmod(0o755)
    return repo, base, head, exe


def test_compound_paths_are_all_extracted(tmp_path):
    cmd = "unity test . --mode EditMode -o results-editmode.xml && unity test . --mode PlayMode -o results-playmode.xml"
    assert unity_observer.extract_test_results_paths(cmd, tmp_path, {}) == (
        (tmp_path / "results-editmode.xml").resolve(),
        (tmp_path / "results-playmode.xml").resolve(),
    )
    assert unity_observer.extract_test_results_paths("unity test . --mode EditMode -o results-editmode.xml", tmp_path, {}) == ()
    # Duplicate output path across segments is rejected so an earlier report cannot be overwritten.
    dup = "unity test . --mode EditMode -o shared.xml && unity test . --mode PlayMode -o shared.xml"
    assert unity_observer.extract_test_results_paths(dup, tmp_path, {}) == ()
    # Editor-style -runTests without a result path is rejected.
    no_out = "Unity -batchmode -runTests -testPlatform EditMode && Unity -batchmode -runTests -testPlatform PlayMode -testResults b.xml"
    assert unity_observer.extract_test_results_paths(no_out, tmp_path, {}) == ()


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
    assert len(res.cases) == 2


def test_compound_editmode_failure_still_runs_playmode_for_full_case_set(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    markers = tmp_path / "markers"
    markers.mkdir()
    exe = _fake_cli(tmp_path, {
        "EditMode": (_xml({"Game.EditTests.A": "Failed"}), 8),
        "PlayMode": (_xml({"Game.PlayTests.C": "Passed"}), 0),
    }, marker_dir=markers)
    res = unity_observer.observe(work, _compound(exe), timeout=30)
    assert res.outcome == "assertion", res
    assert len(res.cases) == 2
    assert (markers / "ran-PlayMode").is_file()

    # Exact case set matches a passing run so red-first and mutation checks agree.
    exe_pass = _fake_cli(tmp_path / "pass", {
        "EditMode": (_xml({"Game.EditTests.A": "Passed"}), 0),
        "PlayMode": (_xml({"Game.PlayTests.C": "Passed"}), 0),
    })
    res_pass = unity_observer.observe(work, _compound(exe_pass), timeout=30)
    assert res_pass.ok
    assert res.cases == res_pass.cases


def test_compound_shared_case_names_across_modes(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    exe = _fake_cli(tmp_path, {
        "EditMode": (_xml({"Game.EditTests.A": "Passed"}), 0),
        "PlayMode": (_xml({"Game.EditTests.A": "Passed", "Game.PlayTests.C": "Failed"}), 8),
    })
    res = unity_observer.observe(work, _compound(exe), timeout=30)
    assert res.outcome == "assertion", res
    assert len(res.cases) == 3


def test_compound_stale_playmode_report_is_not_reused(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    stale = work / "results-playmode.xml"
    stale.write_bytes(_xml({"Game.PlayTests.C": "Passed"}))
    old = 1_600_000_000
    os.utime(stale, (old, old))
    # PlayMode exits 0 without writing a fresh report: stale XML must not satisfy it.
    exe = _fake_cli(tmp_path, {
        "EditMode": (_xml({"Game.EditTests.A": "Failed"}), 8),
        "PlayMode": (None, 0),
    })
    res = unity_observer.observe(work, _compound(exe), timeout=30)
    assert res.outcome == "incomplete", res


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


def test_compound_segment_rc_xml_mismatch_fails_closed(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    # EditMode exits non-zero with 0 failed cases in XML; PlayMode fails legitimately.
    exe = _fake_cli(tmp_path, {
        "EditMode": (_xml({"Game.EditTests.A": "Passed"}), 8),
        "PlayMode": (_xml({"Game.PlayTests.C": "Failed"}), 8),
    })
    res = unity_observer.observe(work, _compound(exe), timeout=30)
    assert res.outcome == "incomplete", res

    # EditMode exits 0 with a failed case in XML; PlayMode fails legitimately.
    exe2 = _fake_cli(tmp_path / "two", {
        "EditMode": (_xml({"Game.EditTests.A": "Failed"}), 0),
        "PlayMode": (_xml({"Game.PlayTests.C": "Failed"}), 8),
    })
    res2 = unity_observer.observe(work, _compound(exe2), timeout=30)
    assert res2.outcome == "incomplete", res2


def test_compound_compile_error_stops_immediately(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    markers = tmp_path / "markers"
    markers.mkdir()
    exe = _fake_cli(
        tmp_path,
        {
            "EditMode": (_xml({"Game.EditTests.A": "Failed"}), 1),
            "PlayMode": (_xml({"Game.PlayTests.C": "Passed"}), 0),
        },
        stdout_by_mode={"EditMode": "Assets/Scripts/Layout.cs(1,1): error CS1002: ; expected"},
        marker_dir=markers,
    )
    res = unity_observer.observe(work, _compound(exe), timeout=30)
    assert res.outcome == "incomplete", res
    assert not (markers / "ran-PlayMode").exists()


def test_compound_prereq_and_trailing_checks(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    markers = tmp_path / "markers"
    markers.mkdir()
    exe = _fake_cli(tmp_path, {
        "EditMode": (_xml({"Game.EditTests.A": "Failed"}), 8),
        "PlayMode": (_xml({"Game.PlayTests.C": "Passed"}), 0),
    }, marker_dir=markers)
    trailing_marker = markers / "ran-trailing"

    # Failing prereq stops before running any Unity segment.
    cmd_bad_pre = f"false && {_compound(exe)}"
    res_pre = unity_observer.observe(work, cmd_bad_pre, timeout=30)
    assert res_pre.outcome == "incomplete", res_pre
    assert not (markers / "ran-EditMode").exists()
    assert not (markers / "ran-PlayMode").exists()

    # Failing EditMode still runs PlayMode, but skips trailing check after &&.
    cmd_trailing = f"true && {_compound(exe)} && touch {shlex.quote(str(trailing_marker))}"
    res_fail = unity_observer.observe(work, cmd_trailing, timeout=30)
    assert res_fail.outcome == "assertion", res_fail
    assert len(res_fail.cases) == 2
    assert (markers / "ran-PlayMode").is_file()
    assert not trailing_marker.exists()

    # Passing Unity segments run trailing check; a failing trailing check fails closed.
    exe_pass = _fake_cli(tmp_path / "pass", {
        "EditMode": (_xml({"Game.EditTests.A": "Passed"}), 0),
        "PlayMode": (_xml({"Game.PlayTests.C": "Passed"}), 0),
    })
    res_bad_trail = unity_observer.observe(work, f"{_compound(exe_pass)} && false", timeout=30)
    assert res_bad_trail.outcome == "incomplete", res_bad_trail


def test_compound_timeout_budget_shared_across_segments(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    markers = tmp_path / "markers"
    markers.mkdir()
    exe = _fake_cli(
        tmp_path,
        {
            "EditMode": (_xml({"Game.EditTests.A": "Passed"}), 0),
            "PlayMode": (_xml({"Game.PlayTests.C": "Passed"}), 0),
        },
        marker_dir=markers,
        sleep_by_mode={"EditMode": 0.4, "PlayMode": 0.4},
    )
    res = unity_observer.observe(work, _compound(exe), timeout=0.5)
    assert res.outcome == "incomplete", res


def test_compound_red_first_and_mutants_pass_when_editmode_fails(tmp_path):
    repo, base, _head, exe = _make_unity_git_repo(tmp_path)
    cmd = _compound(exe)
    changed = (
        "Assets/Scripts/Layout.cs",
        "Assets/Tests/EditMode/LayoutEditTests.cs",
    )

    rf = red_first.check(repo, base, changed, cmd, timeout=30, runner="unity")
    assert rf.red and rf.green, rf
    assert rf.cases == 3

    spec = MutantSpec("m1", "Assets/Scripts/Layout.cs", "Margin = 20", "Margin = 0")
    mres = mutants.run_mutants(
        [spec], changed, repo, tmp_path / "mut-scratch", cmd, base,
        runner="unity", timeout=30, mutant_workers=1,
    )
    assert len(mres) == 1
    assert mres[0].status == "killed", mres[0]


def test_compound_red_first_still_rejects_genuine_collection_change(tmp_path):
    repo, base, _head, _ = _make_unity_git_repo(tmp_path)
    bindir = tmp_path / "drop-bin"
    bindir.mkdir()
    exe = bindir / "unity"
    exe.write_text(
        "#!/bin/sh\n"
        'mode=""; out=""\n'
        'while [ $# -gt 0 ]; do\n'
        '  case "$1" in --mode) mode="$2"; shift;; -o|--output) out="$2"; shift;; esac\n'
        '  shift\n'
        'done\n'
        'if [ "$mode" = "EditMode" ]; then\n'
        '  if grep -q "Margin = 20" Assets/Scripts/Layout.cs; then\n'
        '    cat > "$out" <<EOF\n'
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<test-run id="2" testcasecount="2" result="Passed" total="2" passed="2" failed="0" inconclusive="0" skipped="0">\n'
        '  <test-case fullname="Game.EditTests.Existing" classname="Game.EditTests" name="Existing" result="Passed"/>\n'
        '  <test-case fullname="Game.EditTests.MarginPositive" classname="Game.EditTests" name="MarginPositive" result="Passed"/>\n'
        '</test-run>\n'
        'EOF\n'
        '    exit 0\n'
        '  else\n'
        '    cat > "$out" <<EOF\n'
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<test-run id="2" testcasecount="1" result="Failed(Child)" total="1" passed="0" failed="1" inconclusive="0" skipped="0">\n'
        '  <test-case fullname="Game.EditTests.MarginPositive" classname="Game.EditTests" name="MarginPositive" result="Failed"><failure><message>Expected: 20 But was: 0</message></failure></test-case>\n'
        '</test-run>\n'
        'EOF\n'
        '    exit 8\n'
        '  fi\n'
        'fi\n'
        'if [ "$mode" = "PlayMode" ]; then\n'
        '  cat > "$out" <<EOF\n'
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<test-run id="2" testcasecount="1" result="Passed" total="1" passed="1" failed="0" inconclusive="0" skipped="0">\n'
        '  <test-case fullname="Game.PlayTests.TapOutside" classname="Game.PlayTests" name="TapOutside" result="Passed"/>\n'
        '</test-run>\n'
        'EOF\n'
        '  exit 0\n'
        'fi\n'
        'exit 1\n'
    )
    exe.chmod(0o755)
    changed = (
        "Assets/Scripts/Layout.cs",
        "Assets/Tests/EditMode/LayoutEditTests.cs",
    )
    rf = red_first.check(repo, base, changed, _compound(exe), timeout=30, runner="unity")
    assert not rf.red
    assert "test collection changed" in rf.detail
